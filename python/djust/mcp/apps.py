"""Serve a LiveView inside an AI chat client, as an MCP App.

MCP Apps (``io.modelcontextprotocol/ui``) lets an MCP tool name an HTML
resource that the chat client shows in a sandboxed iframe. The sandbox blocks
every network connection the server does not declare, sends no session cookie
and gives the page an origin of its own, so a LiveView's WebSocket cannot be
opened from there. The one channel that is always open is the host's proxy for
MCP tool calls, so this module carries the socket over it:

* the page is djust's ordinary client, inlined, plus a small bridge
  (``static/djust/mcp-app-bridge.js``) that stands in for ``WebSocket``;
* every frame the client sends goes to an app-only MCP tool, which feeds it to
  an ordinary :class:`~djust.websocket.LiveViewConsumer` and returns the frames
  the consumer answered with;
* server-initiated updates (``tick_every``, ``push_to_view``, ``@live_task``,
  ``live_queries``) are pushed without polling via MCP resource subscriptions
  (``notifications/resources/updated``) and an event-driven wait channel;
* multi-process deployments persist connection checkpoints through
  ``DJUST_STATE_STORE`` so any worker can rehydrate a live session seamlessly;
* relative ``/static/`` CSS and images are automatically bundled as data URIs;
* same-view navigation (``dj-patch``), allowlisted cross-view navigation
  (``dj-navigate`` with ``allowed_views``), and chunked binary uploads work
  through the bridge;
* views can declaratively share structured context with the chat LLM
  (``mcp_context_fields`` / ``get_mcp_context()``) and expose consent-gated
  ``@agent_action`` handlers backed by ADR-002 / ADR-005 envelopes and an
  append-only audit log.

The view, its handlers and its template stay unchanged, and events go through
the same authorization, validation and rate limits as on a web page::

    from mcp.server.mcpserver import MCPServer  # version 1: mcp.server.fastmcp.FastMCP
    from djust.mcp.apps import add_live_view

    server = MCPServer("shop")
    add_live_view(server, OrderBoard, name="show_orders",
                  description="Show the open orders.")
    server.run()
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import inspect
import json
import logging
import re
import secrets
import time
import weakref
from collections import deque
from html.parser import HTMLParser
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
from urllib.parse import urlencode, urlsplit

from asgiref.sync import sync_to_async

from .._exposure_diagnostics import log_failure
from .._protocol import PROTOCOL_VERSION
from ..state_store import ViewStateStore
from ._assets import (
    DEFAULT_MAX_INLINE_ASSET_BYTES,
    inline_css_assets,
    inline_frame_assets,
)
from ._consent import (
    DEFAULT_ENVELOPE_DURATION_S,
    DEFAULT_ENVELOPE_MAX_OPS,
    SCOPES,
    AgentActionMeta,
    AuditEntry,
    ConsentEnvelope,
    ConsentManager,
    agent_action,
)
from ._session_store import (
    ConnectionCheckpoint,
    McpConnectionStore,
    restore_view_state,
    snapshot_view_state,
)

logger = logging.getLogger(__name__)

__all__ = [
    "APP_MIME_TYPE",
    "AuditEntry",
    "ConsentEnvelope",
    "SCOPES",
    "add_live_view",
    "agent_action",
    "get_audit_log",
    "push_mcp_context",
    "send_mcp_message",
]

#: The MIME type that marks an HTML resource as an MCP App.
APP_MIME_TYPE = "text/html;profile=mcp-app"

#: Base client frames the bridge may carry. ``live_redirect_mount`` is gated on
#: ``allowed_views``; ``upload_register`` / ``upload_resume`` on ``allow_uploads``.
_BASE_ALLOWED_FRAMES = frozenset(
    {
        "mount",
        "event",
        "request_html",
        "ping",
        "url_change",
        "mcp_consent_decision",
    }
)
_UPLOAD_FRAMES = frozenset({"upload_register", "upload_resume"})

#: Binary upload frame prefix used to keep text and binary frames strictly ordered
#: inside the ``frames: List[str]`` tool payload.
_BINARY_FRAME_PREFIX = "b64:"
#: Valid djust binary upload opcodes (0x01 chunk, 0x02 complete, 0x03 cancel).
_UPLOAD_BINARY_OPCODES = frozenset({0x01, 0x02, 0x03})
#: Maximum decoded size of a single binary upload frame carried over MCP (1 MiB).
_MAX_UPLOAD_CHUNK_BYTES = 1024 * 1024

#: How long one tool call waits for the replies to the frames it carried. A
#: slower handler's reply is collected by push / wait calls that follow.
_REPLY_TIMEOUT_S = 10.0
#: How long a call lingers after the last reply, for the frames that trail it.
_SETTLE_S = 0.01
#: Maximum time a push-wait call may park waiting for unsolicited server frames.
_MAX_WAIT_S = 25.0
#: The fallback poll interval asked of the bridge while background work is due
#: when push mode is disabled.
_PENDING_POLL_MS = 250
#: A connection nobody used for this long is closed. The client pings every
#: 30 s, so only a page that is gone (or suspended) reaches it.
_IDLE_TIMEOUT_S = 300.0
#: Frames kept for a page that does not collect them, before it is closed.
_MAX_QUEUED_FRAMES = 1000

_ABNORMAL_CLOSE = 1006

_REFUSAL = json.dumps(
    {
        "type": "error",
        "error": "This action is not available in an MCP App.",
        "code": "mcp_app_unavailable",
    }
)


class _Refused(ValueError):
    """A refusal whose message the chat client may see."""


def push_mcp_context(view: Any, context: Union[str, Mapping[str, Any]]) -> None:
    """Push updated context from ``view`` to the hosting AI chat model (``ui/update-model-context``)."""
    payload: Dict[str, Any] = (
        {"text": context} if isinstance(context, str) else {"structuredContent": dict(context)}
    )
    view.push_event("djust:mcp_context", payload)


def send_mcp_message(view: Any, text: str, *, role: str = "user") -> None:
    """Send a chat message from ``view`` to the MCP Apps host (``ui/message``)."""
    if role not in ("user", "assistant"):
        raise ValueError("role must be 'user' or 'assistant', got %r" % (role,))
    view.push_event("djust:mcp_message", {"role": role, "text": str(text)})


class _SubscriptionHub:
    """Per-server registry for MCP ``resources/subscribe`` push notifications."""

    def __init__(self, server: Any) -> None:
        self._server = server
        self._subscribers: Dict[str, "weakref.WeakSet[Any]"] = {}
        self._apps: Dict[str, "_App"] = {}
        self._install_handlers()

    def _install_handlers(self) -> None:
        lowlevel = getattr(self._server, "_mcp_server", None)
        if lowlevel is None or not hasattr(lowlevel, "subscribe_resource"):
            return
        hub = self

        @lowlevel.subscribe_resource()
        async def _on_subscribe(uri: Any) -> None:
            try:
                session = lowlevel.request_context.session
            except LookupError:
                return
            hub._subscribers.setdefault(str(uri), weakref.WeakSet()).add(session)

        @lowlevel.unsubscribe_resource()
        async def _on_unsubscribe(uri: Any) -> None:
            try:
                session = lowlevel.request_context.session
            except LookupError:
                return
            subs = hub._subscribers.get(str(uri))
            if subs is not None:
                subs.discard(session)

    def register_app(self, name: str, app: "_App") -> None:
        self._apps[name] = app

    def get_app(self, name: str) -> Optional["_App"]:
        return self._apps.get(name)

    def has_subscribers(self, uri: str) -> bool:
        bus = getattr(self._server, "_subscriptions", None)
        if bus is not None and getattr(bus, "_listeners", None):
            return True
        subs = self._subscribers.get(uri)
        return bool(subs)

    def notify(self, uri: str) -> None:
        # MCP Python SDK v2 (`MCPServer`) delivers resource updates via its
        # built-in SubscriptionBus (`subscriptions/listen`).
        bus = getattr(self._server, "_subscriptions", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            try:
                from mcp.server.subscriptions import ResourceUpdated
            except ImportError:
                ResourceUpdated = None  # type: ignore[assignment,misc]
            if ResourceUpdated is not None:
                task = loop.create_task(self._publish_v2(bus, ResourceUpdated(uri=uri)))
                _background_tasks.add(task)
                task.add_done_callback(_bg_done)

        subs = self._subscribers.get(uri)
        if not subs:
            return
        from pydantic import AnyUrl

        target = AnyUrl(uri)
        for session in list(subs):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(self._send_one(session, target, uri))
            _background_tasks.add(task)
            task.add_done_callback(_bg_done)

    async def _publish_v2(self, bus: Any, event: Any) -> None:
        try:
            await bus.publish(event)
        except Exception:  # noqa: BLE001 - closed/disconnected client listener
            pass

    async def _send_one(self, session: Any, target: Any, uri_str: str) -> None:
        try:
            await session.send_resource_updated(target)
        except Exception:  # noqa: BLE001 - closed/disconnected client session
            subs = self._subscribers.get(uri_str)
            if subs is not None:
                subs.discard(session)

    def clear_uri(self, uri: str) -> None:
        self._subscribers.pop(uri, None)


_SERVER_HUBS: "weakref.WeakKeyDictionary[Any, _SubscriptionHub]" = weakref.WeakKeyDictionary()


def _hub_for(server: Any) -> _SubscriptionHub:
    hub = _SERVER_HUBS.get(server)
    if hub is None:
        hub = _SubscriptionHub(server)
        _SERVER_HUBS[server] = hub
    return hub


def get_audit_log(server: Any, name: str) -> List[Dict[str, Any]]:
    """Return the append-only ADR-005 consent audit entries for app ``name`` on ``server``."""
    hub = _SERVER_HUBS.get(server)
    if hub is None:
        return []
    app = hub.get_app(name)
    return app.consent.audit_log() if app is not None else []


class _Connection:
    """One in-process LiveView socket, driven by MCP tool calls instead of a network."""

    def __init__(
        self,
        scope: Dict[str, Any],
        owner: Any,
        params: Dict[str, Any],
        *,
        view_path: str,
        url: str,
        on_unsolicited: Optional[Callable[[], None]] = None,
    ) -> None:
        self.scope = scope
        self.owner = owner
        self.params = params
        self.current_view_path = view_path
        self.current_url = url
        self.closed: Optional[int] = None
        self.last_used = time.monotonic()
        self.seq = 0
        self.mounted = False
        self._accepted = False
        self._consumer: Any = None
        self._inbox: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._outbox: "deque[str]" = deque()
        #: What each unanswered frame waits for, and since when; oldest first.
        self._awaiting: Dict[Any, float] = {}
        self._batches: Set[str] = set()
        self._changed = asyncio.Event()
        self._wait_wake = asyncio.Event()
        self._in_exchange = False
        self._push_notified = False
        self._on_unsolicited = on_unsolicited
        self._last_model_context_json: Optional[str] = None
        self._internal_ref: int = 1_000_000_000
        self._task: Optional["asyncio.Task[None]"] = None

    def next_internal_ref(self) -> int:
        self._internal_ref += 1
        return self._internal_ref

    async def open(self) -> None:
        from ..websocket import LiveViewConsumer

        conn = self

        class _McpConsumer(LiveViewConsumer):  # type: ignore[misc]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                conn._consumer = self

        app = _McpConsumer.as_asgi()
        self._inbox.put_nowait({"type": "websocket.connect"})
        # A context of its own, as a server gives each socket: nothing bound
        # for the MCP request that opened it leaks into the view.
        self._task = asyncio.get_running_loop().create_task(
            app(self.scope, self._inbox.get, self._send), context=contextvars.Context()
        )
        self._task.add_done_callback(self._ended)
        await self._wait(lambda: self._accepted)

    @property
    def view_instance(self) -> Any:
        consumer = self._consumer
        return getattr(consumer, "view_instance", None) if consumer is not None else None

    def _ended(self, task: "asyncio.Task[None]") -> None:
        if not task.cancelled() and task.exception() is not None:
            # The exception may quote application state (ADR-038): name only its type.
            logger.error("MCP App connection failed: %s", type(task.exception()).__name__)
        if self.closed is None:
            self.closed = _ABNORMAL_CLOSE
        self._changed.set()
        self._wait_wake.set()

    async def _send(self, message: Dict[str, Any]) -> None:
        kind = message["type"]
        if kind == "websocket.accept":
            self._accepted = True
        elif kind == "websocket.close":
            self.closed = message.get("code") or 1000
        elif kind == "websocket.send" and message.get("text") is not None:
            text = message["text"]
            self._outbox.append(text)
            self._note_reply(json.loads(text))
            if len(self._outbox) > _MAX_QUEUED_FRAMES:
                self.close()
            if not self._in_exchange and not self._push_notified and self._on_unsolicited:
                self._push_notified = True
                self._on_unsolicited()
        self._changed.set()
        self._wait_wake.set()

    def enqueue_server_frame(self, payload: Dict[str, Any]) -> None:
        """Append a synthetic framework frame (e.g. consent prompt) to the outbox."""
        self._outbox.append(json.dumps(payload))
        self._changed.set()
        self._wait_wake.set()
        if not self._in_exchange and not self._push_notified and self._on_unsolicited:
            self._push_notified = True
            self._on_unsolicited()

    def _note_reply(self, frame: Dict[str, Any]) -> None:
        """Track which awaited replies and background batches ``frame`` settles."""
        kind = frame.get("type")
        if frame.get("async_pending") and frame.get("async_batch"):
            self._batches.add(frame["async_batch"])
        elif kind == "async_complete":
            self._batches.discard(frame.get("async_batch", ""))
        if frame.get("ref") is not None and kind not in (
            "upload_registered",
            "upload_resumed",
            "upload_progress",
        ):
            self._awaiting.pop(("event", frame["ref"]), None)
        elif kind == "pong":
            self._awaiting.pop("ping", None)
        elif kind == "error" and self._awaiting:
            # Names no request. Frames are answered in order: the oldest failed.
            del self._awaiting[next(iter(self._awaiting))]
        elif kind == "mount":
            self.mounted = True
            self._awaiting.pop("mount", None)
            self._awaiting.pop("live_redirect_mount", None)
        elif kind in ("render", "patch", "html_update"):
            # A refused mount answers with a ``render`` that navigates;
            # ``url_change`` answers with ``render`` / ``patch``.
            self._awaiting.pop("mount", None)
            self._awaiting.pop("live_redirect_mount", None)
            self._awaiting.pop("url_change", None)
        elif kind == "html_recovery":
            self._awaiting.pop("request_html", None)
        elif kind == "upload_registered":
            self._awaiting.pop("upload_register", None)
        elif kind == "upload_resumed":
            self._awaiting.pop("upload_resume", None)
        elif kind == "upload_progress":
            status = frame.get("status")
            if status in ("complete", "cancelled", "error", "too_large", "refused", "timeout"):
                self._awaiting.pop("upload_binary", None)

    async def _wait(self, done: Callable[[], bool]) -> None:
        deadline = time.monotonic() + _REPLY_TIMEOUT_S
        while not done() and self.closed is None:
            self._changed.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except asyncio.TimeoutError:
                return

    async def wait_for_push(self, wait_ms: int) -> None:
        """Park without polling until an unsolicited frame arrives or a user call wakes us."""
        if self._outbox or self.closed is not None or wait_ms <= 0:
            return
        timeout = min(max(wait_ms, 10) / 1000.0, _MAX_WAIT_S)
        self._wait_wake.clear()
        if self._outbox or self.closed is not None:
            return
        try:
            await asyncio.wait_for(self._wait_wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        self.last_used = time.monotonic()

    async def exchange(self, frames: Sequence[Union[Dict[str, Any], bytes]]) -> None:
        """Deliver text/binary ``frames`` and wait for their replies."""
        now = self.last_used = time.monotonic()
        # Wake any parked wait_for_push call so user events never stall behind it.
        self._wait_wake.set()
        for key, since in list(self._awaiting.items()):
            if now - since > _IDLE_TIMEOUT_S:  # never answered: stop waiting for it
                del self._awaiting[key]
        self._in_exchange = True
        try:
            for item in frames:
                if isinstance(item, bytes):
                    opcode = item[0] if item else 0
                    if opcode in (0x02, 0x03):
                        self._awaiting["upload_binary"] = now
                    self._inbox.put_nowait({"type": "websocket.receive", "bytes": item})
                    continue
                kind = item["type"]
                if kind != "event":
                    self._awaiting[kind] = now
                elif item.get("ref") is not None:
                    self._awaiting[("event", item["ref"])] = now
                self._inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(item)})
            if frames:
                await self._wait(lambda: not self._awaiting)
                await asyncio.sleep(_SETTLE_S)
        finally:
            self._in_exchange = False
            self.last_used = time.monotonic()

    def take(self) -> List[str]:
        frames = list(self._outbox)
        self._outbox.clear()
        self._push_notified = False
        if frames:
            self.seq += 1
        return frames

    def extract_model_context(
        self, *, force: bool = False, update_cache: bool = True
    ) -> Optional[Dict[str, Any]]:
        """Read declarative MCP model context from the mounted LiveView, when changed."""
        view = self.view_instance
        if view is None:
            return None
        ctx: Optional[Dict[str, Any]] = None
        getter = getattr(view, "get_mcp_context", None)
        if callable(getter):
            raw = getter()
            if isinstance(raw, Mapping):
                ctx = dict(raw)
            elif isinstance(raw, str) and raw:
                ctx = {"summary": raw}
        else:
            fields = getattr(view, "mcp_context_fields", None)
            if fields:
                ctx = {}
                for field_name in fields:
                    if hasattr(view, field_name):
                        val = getattr(view, field_name)
                        ctx[str(field_name)] = val
        if ctx is None:
            return None
        try:
            serialized = json.dumps(ctx, sort_keys=True, default=str)
        except TypeError:
            serialized = repr(ctx)
        if not force and serialized == self._last_model_context_json:
            return None
        if update_cache:
            self._last_model_context_json = serialized
        return json.loads(serialized)

    @property
    def busy(self) -> bool:
        return bool(self._awaiting or self._batches)

    def close(self) -> None:
        """Disconnect as a closed browser tab does: the view's cleanup runs."""
        if self.closed is None:
            self.closed = 1000
        self._inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        self._changed.set()
        self._wait_wake.set()

    async def finished(self) -> None:
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=_REPLY_TIMEOUT_S)


class _TextOf(HTMLParser):
    """The visible text of rendered HTML, one line per run."""

    _SKIPPED = ("script", "style", "template")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: List[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self._skipping += tag in self._SKIPPED

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIPPED and self._skipping:
            self._skipping -= 1

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if text and not self._skipping:
            self.lines.append(text)


def _html_text(html: str) -> str:
    parser = _TextOf()
    parser.feed(html)
    parser.close()
    return "\n".join(parser.lines)


def _default_host() -> str:
    """A host ``ALLOWED_HOSTS`` accepts, for the requests the views see."""
    from django.conf import settings

    for host in settings.ALLOWED_HOSTS:
        if "*" not in host:
            return str(host).lstrip(".")
    return "localhost"


def _static_text(name: str) -> str:
    """The text of a static file, found as ``collectstatic`` finds it."""
    from django.contrib.staticfiles import finders

    path = finders.find(name)
    if not path:
        raise ValueError("static file %r not found" % name)
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _inline_script(source: str) -> str:
    """JavaScript that cannot end its own ``<script>`` element.

    ``</script`` and ``<!--`` can only occur inside a string, template or
    regular expression literal, where the escaped forms mean the same.
    """
    source = re.sub(r"</(script)", r"<\\/\1", source, flags=re.IGNORECASE)
    return source.replace("<!--", "<\\!--")


def _inline_style(source: str) -> str:
    return re.sub(r"</(style)", r"<\\/\1", source, flags=re.IGNORECASE)


def _open_session(user: Any) -> Tuple[Any, Any]:
    """A session logged in as ``user``, and the user it holds.

    Read back through the authentication backend, as ``AuthenticationMiddleware``
    does for a page: a deactivated user becomes ``AnonymousUser``.
    """
    from types import SimpleNamespace

    from django.contrib.auth import get_user

    # The helper djust.testing uses: it writes the keys login() writes, which
    # every turn's re-authorization reads back.
    from .._testing_live import live_session

    session = live_session(user)
    return session, get_user(SimpleNamespace(session=session))


def _reopen_session(session_key: str, user: Any) -> Tuple[Any, Any]:
    """Re-open an existing Django session on another worker and re-verify ``user``."""
    import importlib
    from types import SimpleNamespace

    from django.conf import settings
    from django.contrib.auth import get_user

    engine = importlib.import_module(settings.SESSION_ENGINE)
    session = engine.SessionStore(session_key=session_key)
    if session_key and session.exists(session_key):
        session.load()
        principal = get_user(SimpleNamespace(session=session))
        # Verify the loaded session's principal still matches the caller (and is active)
        if getattr(principal, "pk", None) == getattr(user, "pk", None):
            return session, principal
    return _open_session(user)


def _save_session(session: Any) -> None:
    session.save()


def _delete_session(session: Any) -> None:
    session.delete()


def _view_supports_push(view_class: type) -> bool:
    """Return ``True`` when ``view_class`` uses server-push features."""
    if getattr(view_class, "tick_every", None):
        return True
    if getattr(view_class, "live_queries", False):
        return True
    if getattr(view_class, "mcp_push", False):
        return True
    try:
        from ..live_tasks import LiveTaskMixin

        if issubclass(view_class, LiveTaskMixin):
            return True
    except ImportError:
        pass
    try:
        from ..presence import PresenceMixin

        if issubclass(view_class, PresenceMixin):
            return True
    except ImportError:
        pass
    from .._class_snapshot import namespace

    for cls in view_class.__mro__:
        for attr in namespace(cls).values():
            if getattr(attr, "_is_live_task", False):
                return True
    return False


def _discover_agent_actions(
    view_class: type,
    agent_actions: Union[bool, Sequence[str]],
) -> Dict[str, AgentActionMeta]:
    """Discover ``@agent_action`` handlers on ``view_class`` (ADR-002 / ADR-005)."""
    if agent_actions is False:
        return {}
    from .._class_snapshot import namespace

    found: Dict[str, AgentActionMeta] = {}
    for cls in reversed(view_class.__mro__):
        for name, raw in namespace(cls).items():
            if name.startswith("_"):
                continue
            fn = raw
            meta = getattr(fn, "_djust_agent_action", None)
            if meta is None:
                unwrapped = inspect.unwrap(fn) if callable(fn) else None
                if unwrapped is not None:
                    meta = getattr(unwrapped, "_djust_agent_action", None)
            if isinstance(meta, AgentActionMeta):
                found[name] = meta
    if isinstance(agent_actions, Sequence) and not isinstance(agent_actions, (str, bytes)):
        explicit: Dict[str, AgentActionMeta] = {}
        for action_name in agent_actions:
            handler = getattr(view_class, action_name, None)
            if not callable(handler):
                raise ValueError(
                    "agent_actions entry %r is not a callable method on %s"
                    % (action_name, view_class.__name__)
                )
            explicit[action_name] = found.get(
                action_name,
                AgentActionMeta(
                    scope="click",
                    destructive=False,
                    description=(handler.__doc__ or "").strip().splitlines()[0]
                    if handler.__doc__
                    else "",
                ),
            )
        return explicit
    return found


def _view_dotted_path(view_class: type) -> str:
    return "%s.%s" % (view_class.__module__, view_class.__qualname__)


class _App:
    """One LiveView class published as an MCP App."""

    def __init__(
        self,
        view_class: type,
        view_path: str,
        name: str,
        title: str,
        *,
        url: str,
        host: str,
        stylesheets: Sequence[str],
        get_user: Optional[Callable[[Any], Any]],
        poll_interval: Optional[float],
        max_connections: int,
        hub: _SubscriptionHub,
        push: Optional[bool] = None,
        inline_static_assets: bool = True,
        max_inline_asset_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
        allowed_views: Sequence[Tuple[type, str]] = (),
        allow_uploads: bool = True,
        state_store: Optional[ViewStateStore] = None,
        agent_actions: Union[bool, Sequence[str]] = True,
        consent_timeout: float = 0.0,
    ) -> None:
        self.name = name
        self.view_class = view_class
        self.view_path = view_path
        self.socket_tool = "%s_socket" % name
        self.act_tool = "%s_act" % name
        self.resource_uri = "ui://djust/%s" % name
        self.title = title
        self.url = url
        self.host = host
        self.stylesheets = stylesheets
        self.get_user = get_user
        self.poll_ms = int(poll_interval * 1000) if poll_interval else None
        self.max_connections = max_connections
        self.hub = hub
        self.push_enabled = _view_supports_push(view_class) if push is None else bool(push)
        self.inline_static_assets = bool(inline_static_assets)
        self.max_inline_asset_bytes = int(max_inline_asset_bytes)
        self.allow_uploads = bool(allow_uploads)
        self.consent_timeout = max(0.0, float(consent_timeout))
        # Navigation allowlist: empty sequence means cross-view navigation is disabled.
        self._navigation_enabled = bool(allowed_views)
        self._allowed_view_classes: Set[type] = {view_class}
        self._allowed_view_paths: Dict[str, type] = {view_path: view_class}
        for vcls, vpath in allowed_views:
            self._allowed_view_classes.add(vcls)
            self._allowed_view_paths[vpath] = vcls
            self._allowed_view_paths[_view_dotted_path(vcls)] = vcls
        self.connection_store = McpConnectionStore(name, explicit_store=state_store)
        self.agent_actions = _discover_agent_actions(view_class, agent_actions)
        self.consent = ConsentManager(view_path)
        self.parameters = self._mount_parameters(view_class)
        self._arguments = self._arguments_model()
        self._connections: Dict[str, _Connection] = {}
        self._opening = 0

    def stream_uri(self, connection_id: str) -> str:
        return "ui://djust/%s/stream/%s" % (self.name, connection_id)

    # -- the tool's arguments, taken from the view's mount() ----------------

    @staticmethod
    def _mount_parameters(view_class: type) -> List[inspect.Parameter]:
        """``mount()``'s named parameters: the arguments the model may pass."""
        mount = inspect.unwrap(getattr(view_class, "mount"))
        named = [
            parameter.replace(kind=inspect.Parameter.KEYWORD_ONLY)
            for parameter in inspect.signature(mount).parameters.values()
            if parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
        ][2:]  # self, request
        # Evaluated one by one: ``request: HttpRequest`` often names an import
        # that exists for the type checker only.
        return [
            parameter.replace(
                annotation=eval(parameter.annotation, mount.__globals__)  # noqa: S307  # nosec B307 - the project's own source
            )
            if isinstance(parameter.annotation, str)
            else parameter
            for parameter in named
        ]

    def _arguments_model(self) -> Any:
        from pydantic import create_model

        fields: Dict[str, Any] = {
            parameter.name: (
                Any if parameter.annotation is parameter.empty else parameter.annotation,
                ... if parameter.default is parameter.empty else parameter.default,
            )
            for parameter in self.parameters
        }
        return create_model("MountArguments", **fields)

    def mount_params(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        """Validated mount parameters, shaped like a page's query parameters.

        Supports scalar values and flat lists of scalar values; ``None`` is
        omitted so ``mount()``'s own default applies.
        """
        params = self._arguments.model_validate(dict(arguments)).model_dump(mode="json")
        for key, value in params.items():
            if isinstance(value, dict):
                raise _Refused("argument %r must be a scalar or flat list of scalars" % key)
            if isinstance(value, list) and any(isinstance(item, (list, dict)) for item in value):
                raise _Refused("argument %r must be a scalar or flat list of scalars" % key)
        return {key: value for key, value in params.items() if value is not None}

    # -- connections ---------------------------------------------------------

    async def _user(self, context: Any) -> Any:
        from django.contrib.auth.models import AnonymousUser

        if self.get_user is None:
            return AnonymousUser()
        try:
            if inspect.iscoroutinefunction(self.get_user):
                user = await self.get_user(context)
            else:
                user = await sync_to_async(self.get_user)(context)
        except Exception as exc:
            # Version 1 of the MCP package would send the exception's text to the chat client.
            log_failure(logger, exc, "MCP App get_user failed", traceback=True)
            raise _Refused("could not determine the user") from None
        return user if user is not None else AnonymousUser()

    def _build_scope(self, session: Any, principal: Any) -> Dict[str, Any]:
        host = self.host.encode("ascii")
        return {
            "type": "websocket",
            "path": "/ws/live/",
            "query_string": b"protocol=%d" % PROTOCOL_VERSION,
            # The page has no usable Origin. What authenticates a frame is
            # the MCP connection it came through, so the socket is opened
            # as the site's own page would open it.
            "headers": [(b"host", host), (b"origin", b"https://" + host)],
            "scheme": "wss",
            "subprotocols": [],
            "user": principal,
            "session": session,
        }

    def _notify_connection_updated(self, connection_id: str) -> None:
        self.hub.notify(self.stream_uri(connection_id))
        self.hub.notify(self.resource_uri)

    async def connect(
        self,
        context: Any,
        arguments: Mapping[str, Any],
        *,
        connection_id: Optional[str] = None,
    ) -> _Connection:
        params = self.mount_params(arguments)
        user = await self._user(context)
        self._expire()
        if len(self._connections) + self._opening >= self.max_connections:
            raise _Refused("too many open views; close one and try again")
        self._opening += 1
        try:
            session, principal = await sync_to_async(_open_session)(user)
            scope = self._build_scope(session, principal)
            on_unsolicited = (
                (lambda cid=connection_id: self._notify_connection_updated(cid))
                if connection_id
                else None
            )
            connection = _Connection(
                scope,
                user.pk,
                params,
                view_path=self.view_path,
                url=self.url,
                on_unsolicited=on_unsolicited,
            )
            try:
                await connection.open()
            except BaseException:
                self._disconnect(connection)
                raise
        finally:
            self._opening -= 1
        return connection

    async def _rehydrate(
        self,
        context: Any,
        connection_id: str,
        user: Any,
    ) -> Optional[_Connection]:
        """Reload a connection checkpointed in ``DJUST_STATE_STORE`` on another worker."""
        if not self.connection_store.enabled:
            return None
        checkpoint = await sync_to_async(self.connection_store.load_checkpoint)(
            connection_id, user.pk
        )
        if checkpoint is None:
            return None
        if checkpoint.view_path not in self._allowed_view_paths:
            return None
        self._expire()
        if len(self._connections) + self._opening >= self.max_connections:
            return None
        self._opening += 1
        try:
            session, principal = await sync_to_async(_reopen_session)(checkpoint.session_key, user)
            # Re-verify that reopening through Django's auth backend kept the same active user
            if getattr(principal, "pk", None) != user.pk:
                return None
            scope = self._build_scope(session, principal)
            conn = _Connection(
                scope,
                user.pk,
                checkpoint.params,
                view_path=checkpoint.view_path,
                url=checkpoint.url,
                on_unsolicited=lambda cid=connection_id: self._notify_connection_updated(cid),
            )
            try:
                await conn.open()
                # Mount silently on this worker so LiveViewConsumer initializes its Rust baseline.
                await conn.exchange(
                    [
                        {
                            "type": "mount",
                            "protocol": PROTOCOL_VERSION,
                            "view": checkpoint.view_path,
                            "url": checkpoint.url,
                            "params": checkpoint.params,
                        }
                    ]
                )
                # Discard the silent mount frame and restore persisted view state + baseline.
                conn._outbox.clear()
                view = conn.view_instance
                if view is not None and checkpoint.state_values:
                    restore_view_state(view, checkpoint.state_values)
                    if hasattr(view, "_sync_state_to_rust") and hasattr(view, "render_with_diff"):
                        from ..sync_turn import sync_step

                        await sync_to_async(sync_step(view, "render", view._sync_state_to_rust))()
                        await sync_to_async(sync_step(view, "render", view.render_with_diff))()
                conn.seq = checkpoint.seq
                conn._outbox.clear()
                if checkpoint.consent_envelope is not None:
                    self.consent.restore_envelope(
                        ConsentEnvelope.from_dict(checkpoint.consent_envelope)
                    )
            except BaseException:
                self._disconnect(conn)
                raise
        finally:
            self._opening -= 1
        self._connections[connection_id] = conn
        self._watch(connection_id)
        return conn

    async def _checkpoint(self, connection_id: str, conn: _Connection) -> None:
        """Persist the connection's latest state to ``DJUST_STATE_STORE`` if enabled."""
        if not self.connection_store.enabled or conn.closed is not None or not conn.mounted:
            return
        session = conn.scope.get("session")
        session_key = getattr(session, "session_key", None) or ""
        if session is not None and not session_key:
            await sync_to_async(_save_session)(session)
            session_key = getattr(session, "session_key", "") or ""
        env = self.consent.active_envelope(connection_id)
        checkpoint = ConnectionCheckpoint(
            connection_id=connection_id,
            session_key=session_key,
            owner_pk=conn.owner,
            view_path=conn.current_view_path,
            url=conn.current_url,
            params=dict(conn.params),
            state_values=snapshot_view_state(conn.view_instance),
            seq=conn.seq,
            expires_at=time.time() + _IDLE_TIMEOUT_S,
            consent_envelope=env.to_dict() if env is not None else None,
        )
        await sync_to_async(self.connection_store.save_checkpoint)(checkpoint)

    def _disconnect(
        self,
        connection: _Connection,
        *,
        delete_session: bool = True,
    ) -> "asyncio.Task[None]":
        """Close ``connection`` and delete the session made for it.

        A task of its own, so a cancelled tool call does not cut it short.
        """

        async def disconnect() -> None:
            connection.close()
            await connection.finished()
            if delete_session:
                await sync_to_async(_delete_session)(connection.scope["session"])

        task = asyncio.get_running_loop().create_task(disconnect())
        _background_tasks.add(task)
        task.add_done_callback(_bg_done)
        return task

    def _drop(self, key: str, *, delete_store: bool = True) -> None:
        connection = self._connections.pop(key, None)
        self.consent.drop_connection(key)
        self.hub.clear_uri(self.stream_uri(key))
        if connection is not None:
            if delete_store and self.connection_store.enabled:
                owner_pk = connection.owner
                task = asyncio.get_running_loop().create_task(
                    sync_to_async(self.connection_store.delete_checkpoint)(key, owner_pk)
                )
                _background_tasks.add(task)
                task.add_done_callback(_bg_done)
            self._disconnect(connection, delete_session=delete_store)

    def _expire(self) -> None:
        oldest = time.monotonic() - _IDLE_TIMEOUT_S
        for key, connection in list(self._connections.items()):
            if connection.last_used < oldest or connection.closed is not None:
                self._drop(key)

    def _watch(self, key: str) -> None:
        """Close the connection once idle, with no further tool call needed."""
        connection = self._connections.get(key)
        if connection is None:
            return
        remaining = connection.last_used + _IDLE_TIMEOUT_S - time.monotonic()
        if remaining <= 0 or connection.closed is not None:
            self._drop(key)
            return
        asyncio.get_running_loop().call_later(remaining + 1, self._watch, key)

    # -- frame validation & rewriting ----------------------------------------

    def _resolve_navigation_target(self, frame: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Validate a ``live_redirect_mount`` destination against ``allowed_views``."""
        if not self._navigation_enabled:
            return None
        from django.urls import Resolver404, resolve

        raw_url = str(frame.get("url") or "").strip()
        raw_view = str(frame.get("view") or "").strip()

        # First: try Django URLconf resolution on the requested path.
        if raw_url:
            parsed = urlsplit(raw_url)
            if parsed.scheme or parsed.netloc:
                return None  # external URLs belong to ui/open-link, not live_redirect
            path = parsed.path or "/"
            try:
                match = resolve(path)
                view_cls = getattr(match.func, "view_class", None)
                if view_cls in self._allowed_view_classes:
                    return _view_dotted_path(view_cls), raw_url
            except Resolver404:
                pass

        # Second: allow explicit view-path navigation ONLY when the view is in allowed_views.
        if raw_view and raw_view in self._allowed_view_paths:
            target_cls = self._allowed_view_paths[raw_view]
            safe_url = raw_url if (raw_url and not urlsplit(raw_url).netloc) else self.url
            return _view_dotted_path(target_cls), safe_url

        return None

    def _decode_binary_frame(self, raw: str) -> Optional[bytes]:
        if not self.allow_uploads:
            return None
        encoded = raw[len(_BINARY_FRAME_PREFIX) :]
        # Base64 expands 3 bytes into 4 chars; fast-reject oversized payloads before decoding.
        if len(encoded) > (_MAX_UPLOAD_CHUNK_BYTES * 4 // 3) + 8:
            return None
        try:
            decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (ValueError, binascii.Error, UnicodeEncodeError):
            return None
        if len(decoded) < 17 or len(decoded) > _MAX_UPLOAD_CHUNK_BYTES:
            return None
        if decoded[0] not in _UPLOAD_BINARY_OPCODES:
            return None
        return decoded

    def _frame(self, raw: str, connection: _Connection) -> Optional[Union[Dict[str, Any], bytes]]:
        """Validate and normalize one client frame; ``None`` for an unsupported/refused one."""
        if raw.startswith(_BINARY_FRAME_PREFIX):
            return self._decode_binary_frame(raw)
        frame = json.loads(raw)
        if not isinstance(frame, dict):
            raise ValueError("a frame must be an object")
        if frame.get("target_id") is not None:
            return None
        kind = frame.get("type")
        if kind == "live_redirect_mount":
            target = self._resolve_navigation_target(frame)
            if target is None:
                return None
            target_view, target_url = target
            connection.current_view_path = target_view
            connection.current_url = target_url
            frame["view"] = target_view
            frame["url"] = target_url
            return frame
        if kind in _UPLOAD_FRAMES:
            return frame if self.allow_uploads else None
        if kind not in _BASE_ALLOWED_FRAMES:
            return None
        if kind == "mount":
            # The page names neither the view nor its URL, and its arguments
            # are those the connection was opened with, validated as the
            # model's are: it reaches only what the model's tool could show.
            frame.update(self._mount_fields(connection))
        elif kind == "url_change":
            # Same-view dj-patch: lock the path to the mounted view's current path
            # and keep only flat query params.
            params = frame.get("params")
            if params is not None and not isinstance(params, dict):
                return None
            base_path = urlsplit(connection.current_url).path or "/"
            if params:
                flat = {str(k): str(v) for k, v in params.items() if v is not None}
                connection.current_url = "%s?%s" % (base_path, urlencode(flat))
            else:
                connection.current_url = base_path
            frame["url"] = connection.current_url
        return frame

    def _mount_fields(self, connection: _Connection) -> Dict[str, Any]:
        return {
            "view": connection.current_view_path,
            "url": connection.current_url,
            "params": connection.params,
        }

    def _prepare_frames(self, raw_frames: List[str]) -> List[str]:
        if not self.inline_static_assets:
            return raw_frames
        return [inline_frame_assets(f, max_bytes=self.max_inline_asset_bytes) for f in raw_frames]

    # -- consent decisions from the authenticated iframe ----------------------

    async def _handle_consent_decision(
        self,
        connection_id: str,
        conn: _Connection,
        frame: Dict[str, Any],
    ) -> None:
        decision = str(frame.get("decision") or "")
        request_id = str(frame.get("request_id") or "")
        if decision == "revoke":
            self.consent.revoke(connection_id, by="subject")
            conn.enqueue_server_frame(
                {
                    "type": "push_event",
                    "event": "djust:mcp_consent_status",
                    "payload": {"active": False},
                }
            )
            return

        req = self.consent.pop_request(request_id)
        if req is None or req.connection_id != connection_id or req.subject_user_id != conn.owner:
            return

        if decision == "deny":
            req.decision = "denied"
            self.consent.record(
                envelope_id=None,
                connection_id=connection_id,
                subject_user_id=conn.owner,
                action=req.action,
                scope=req.scope,
                destructive=req.destructive,
                outcome="denied",
                reason=req.reason,
            )
            req.event.set()
            return

        if decision == "allow_session":
            duration_s = float(frame.get("duration_s") or DEFAULT_ENVELOPE_DURATION_S)
            max_ops_raw = frame.get("max_ops", DEFAULT_ENVELOPE_MAX_OPS)
            max_ops = None if max_ops_raw is None else int(max_ops_raw)
            granted_scope = "full" if req.destructive else req.scope
            env = self.consent.grant_envelope(
                connection_id,
                conn.owner,
                granted_scope,
                duration_s=duration_s,
                max_ops=max_ops,
                reason=req.reason,
            )
            req.decision = "allow_session"
            req.envelope = env
            conn.enqueue_server_frame(
                {
                    "type": "push_event",
                    "event": "djust:mcp_consent_status",
                    "payload": {
                        "active": True,
                        "envelope_id": env.envelope_id,
                        "scope": env.scope,
                        "expires_at": env.expires_at,
                        "max_ops": env.max_ops,
                    },
                }
            )
            await self._execute_agent_action(connection_id, conn, req.action, req.params, env, req)
            req.event.set()
            return

        if decision == "allow_once":
            req.decision = "allow_once"
            self.consent.record(
                envelope_id=None,
                connection_id=connection_id,
                subject_user_id=conn.owner,
                action=req.action,
                scope=req.scope,
                destructive=req.destructive,
                outcome="granted_once",
                reason=req.reason,
            )
            await self._execute_agent_action(connection_id, conn, req.action, req.params, None, req)
            req.event.set()

    async def _execute_agent_action(
        self,
        connection_id: str,
        conn: _Connection,
        action: str,
        params: Dict[str, Any],
        envelope: Optional[ConsentEnvelope],
        req: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Run an approved ``@agent_action`` through the real LiveViewConsumer pipeline."""
        meta = self.agent_actions.get(action)
        scope = meta.scope if meta is not None else "read"
        destructive = meta.destructive if meta is not None else False
        if action == "read_context":
            ctx = conn.extract_model_context(force=True, update_cache=False)
            if envelope is not None:
                envelope.record_op()
            self.consent.record(
                envelope_id=envelope.envelope_id if envelope else None,
                connection_id=connection_id,
                subject_user_id=conn.owner,
                action="read_context",
                scope="read",
                destructive=False,
                outcome="executed",
                reason=req.reason if req is not None else "",
            )
            result = {
                "status": "executed",
                "action": "read_context",
                "envelope_id": envelope.envelope_id if envelope else None,
                "modelContext": ctx,
            }
            if req is not None:
                req.result_text = json.dumps(result)
            return result

        ref = conn.next_internal_ref()
        await conn.exchange(
            [{"type": "event", "event": action, "params": dict(params), "ref": ref}]
        )
        if envelope is not None:
            envelope.record_op()
        self.consent.record(
            envelope_id=envelope.envelope_id if envelope else None,
            connection_id=connection_id,
            subject_user_id=conn.owner,
            action=action,
            scope=scope,
            destructive=destructive,
            outcome="executed",
            reason=req.reason if req is not None else "",
        )
        # Notify push subscribers so the iframe sees the live patches immediately.
        self._notify_connection_updated(connection_id)
        await self._checkpoint(connection_id, conn)
        model_ctx = conn.extract_model_context(force=True, update_cache=False)
        ops_remaining = (
            max(0, envelope.max_ops - envelope.ops_executed)
            if (envelope is not None and envelope.max_ops is not None)
            else None
        )
        result = {
            "status": "executed",
            "action": action,
            "envelope_id": envelope.envelope_id if envelope else None,
            "ops_remaining": ops_remaining,
            "modelContext": model_ctx,
        }
        if req is not None:
            req.result_text = json.dumps(result)
        return result

    # -- the tools & resources -----------------------------------------------

    async def _resolve_connection(
        self, context: Any, connection: str
    ) -> Tuple[Optional[_Connection], Any]:
        user = await self._user(context)
        current = self._connections.get(connection)
        if current is None and connection:
            current = await self._rehydrate(context, connection, user)
        if current is None or current.owner != user.pk:
            return None, user
        return current, user

    async def socket(
        self,
        context: Any,
        connection: str,
        frames: Sequence[str],
        arguments: Mapping[str, Any],
        close: bool,
        wait_ms: int = 0,
    ) -> Dict[str, Any]:
        """One bridge call: open, exchange frames, wait for push, or close."""
        if not connection:
            connection = secrets.token_urlsafe(24)
            opened = await self.connect(context, arguments, connection_id=connection)
            self._connections[connection] = opened
            self._watch(connection)
        current, _user = await self._resolve_connection(context, connection)
        if current is None:
            # Expired, or owned by another user: the client reconnects.
            return {
                "connection": "",
                "frames": [],
                "closed": _ABNORMAL_CLOSE,
                "poll": None,
                "push": False,
                "seq": 0,
            }
        if close:
            self._drop(connection, delete_store=True)
            return {
                "connection": "",
                "frames": [],
                "closed": 1000,
                "poll": None,
                "push": False,
                "seq": current.seq,
            }

        checked = [self._frame(raw, current) for raw in frames]
        refused = [_REFUSAL for frame in checked if frame is None]
        consumer_frames: List[Union[Dict[str, Any], bytes]] = []
        for item in checked:
            if item is None:
                continue
            if isinstance(item, dict) and item.get("type") == "mcp_consent_decision":
                await self._handle_consent_decision(connection, current, item)
            else:
                consumer_frames.append(item)

        if consumer_frames:
            await current.exchange(consumer_frames)
            await self._checkpoint(connection, current)
        elif wait_ms > 0 and not refused:
            await current.wait_for_push(wait_ms)

        out_frames = self._prepare_frames(current.take()) + refused
        model_ctx = current.extract_model_context()
        push_active = self.push_enabled or current.busy
        poll_value: Optional[int]
        if current.busy:
            poll_value = _PENDING_POLL_MS
        else:
            poll_value = self.poll_ms

        result: Dict[str, Any] = {
            "connection": connection,
            "frames": out_frames,
            "closed": current.closed,
            "poll": poll_value,
            "push": push_active,
            "seq": current.seq,
            "streamUri": self.stream_uri(connection),
        }
        if model_ctx is not None:
            result["modelContext"] = model_ctx
        if current.closed is not None:
            self._drop(connection, delete_store=True)
        return result

    async def read_stream(self, context: Any, connection: str) -> str:
        """Read handler for ``ui://djust/<name>/stream/{connection}`` subscriptions."""
        current, _user = await self._resolve_connection(context, connection)
        if current is None:
            return json.dumps({"connection": "", "frames": [], "closed": _ABNORMAL_CLOSE, "seq": 0})
        out_frames = self._prepare_frames(current.take())
        model_ctx = current.extract_model_context()
        payload: Dict[str, Any] = {
            "connection": connection,
            "frames": out_frames,
            "closed": current.closed,
            "seq": current.seq,
        }
        if model_ctx is not None:
            payload["modelContext"] = model_ctx
        return json.dumps(payload)

    async def act(
        self,
        context: Any,
        connection: str,
        action: str,
        params: Mapping[str, Any],
        reason: str = "",
        wait_for_consent: bool = False,
    ) -> str:
        """Model-callable, consent-gated agent action tool (ADR-002 / ADR-005)."""
        current, user = await self._resolve_connection(context, connection)
        if current is None:
            raise ValueError("unknown or expired connection")
        if action == "read_context":
            required_scope = "read"
            destructive = False
        elif action in self.agent_actions:
            meta = self.agent_actions[action]
            required_scope = meta.scope
            destructive = meta.destructive
        else:
            self.consent.record(
                envelope_id=None,
                connection_id=connection,
                subject_user_id=user.pk,
                action=action,
                scope="click",
                destructive=False,
                outcome="refused",
                reason="undeclared action",
            )
            raise ValueError("action %r is not an allowed agent action on %s" % (action, self.name))

        envelope = self.consent.active_envelope(connection)
        if envelope is not None and envelope.allows(required_scope, destructive=destructive):
            res = await self._execute_agent_action(
                connection, current, action, dict(params), envelope
            )
            return json.dumps(res)

        req = self.consent.create_request(
            connection_id=connection,
            subject_user_id=user.pk,
            action=action,
            scope=required_scope,
            destructive=destructive,
            params=dict(params),
            reason=reason,
        )
        current.enqueue_server_frame(
            {
                "type": "push_event",
                "event": "djust:mcp_consent_request",
                "payload": req.to_prompt_payload(),
            }
        )
        if wait_for_consent and self.consent_timeout > 0:
            try:
                await asyncio.wait_for(req.event.wait(), self.consent_timeout)
            except asyncio.TimeoutError:
                pass
            if req.decision in ("allow_once", "allow_session") and req.result_text:
                return req.result_text
            if req.decision == "denied":
                return json.dumps(
                    {
                        "status": "denied",
                        "request_id": req.request_id,
                        "action": action,
                    }
                )

        return json.dumps(
            {
                "status": "consent_required",
                "request_id": req.request_id,
                "action": action,
                "scope": required_scope,
                "destructive": destructive,
                "message": "Waiting for user confirmation in the live app.",
            }
        )

    async def text(self, context: Any, arguments: Mapping[str, Any]) -> str:
        """The view's first render as text: what the model reads, and all a
        client without MCP Apps shows."""
        connection = await self.connect(context, arguments)
        try:
            await connection.exchange(
                [{"type": "mount", "protocol": PROTOCOL_VERSION, **self._mount_fields(connection)}]
            )
            for raw in connection.take():
                frame = json.loads(raw)
                if frame.get("type") == "mount":
                    return _html_text(frame.get("html") or "") or self.title
        finally:
            await asyncio.shield(self._disconnect(connection))
        raise _Refused("the view could not be shown (it may need a signed-in user)")

    def html(self) -> str:
        """The app's page: no data in it, so a host may fetch and cache it."""
        from django.utils.html import escape, json_script

        style_chunks: List[str] = []
        for name in self.stylesheets:
            raw_css = _static_text(name)
            if self.inline_static_assets:
                raw_css = inline_css_assets(raw_css, name, max_bytes=self.max_inline_asset_bytes)
            style_chunks.append(raw_css)
        styles = "\n".join(style_chunks)
        config: Dict[str, Any] = {
            "socketTool": self.socket_tool,
            "url": self.url,
            "push": self.push_enabled,
            "allowUploads": self.allow_uploads,
            "allowNavigation": self._navigation_enabled,
        }
        return "".join(
            [
                '<!DOCTYPE html>\n<html><head><meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                "<title>%s</title>" % escape(self.title),
                "<style>%s</style>" % _inline_style(styles) if styles else "",
                json_script(config, "djust-mcp-app"),
                "<script>",
                _inline_script(_static_text("djust/mcp-app-bridge.js")),
                '</script></head><body><div dj-view="%s"></div>' % escape(self.view_path),
                "<script>",
                _inline_script(_static_text("djust/client.min.js")),
                "</script></body></html>",
            ]
        )


#: Background tasks in progress: the event loop keeps only weak references to tasks.
_background_tasks: Set["asyncio.Task[None]"] = set()


def _bg_done(task: "asyncio.Task[None]") -> None:
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("MCP App background task failed: %s", type(task.exception()).__name__)


def _resolve_and_validate_view(view: Union[str, type]) -> Tuple[type, str]:
    from django.utils.module_loading import import_string

    from ..live_view import LiveView
    from ..security.mount import resolve_view_class

    view_class = import_string(view) if isinstance(view, str) else view
    if not (isinstance(view_class, type) and issubclass(view_class, LiveView)):
        raise TypeError("view must be a LiveView class or the dotted path of one")
    view_path = view if isinstance(view, str) else _view_dotted_path(view_class)
    if resolve_view_class(view_path).view_class is not view_class:
        raise ValueError(
            "%s cannot be mounted by its path; define it at module level in an "
            "installed app, or list its module in LIVEVIEW_ALLOWED_MODULES" % view_path
        )
    return view_class, view_path


def add_live_view(
    server: Any,
    view: Union[str, type],
    *,
    name: str,
    description: str,
    title: str = "",
    url: str = "/",
    host: str = "",
    stylesheets: Sequence[str] = (),
    get_user: Optional[Callable[[Any], Any]] = None,
    poll_interval: Optional[float] = None,
    csp: Optional[Mapping[str, Sequence[str]]] = None,
    max_connections: int = 32,
    push: Optional[bool] = None,
    inline_static_assets: bool = True,
    max_inline_asset_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
    allowed_views: Sequence[Union[str, type]] = (),
    allow_uploads: bool = True,
    state_store: Optional[ViewStateStore] = None,
    agent_actions: Union[bool, Sequence[str]] = True,
    consent_timeout: float = 0.0,
) -> None:
    """Publish ``view`` on ``server`` as an MCP App tool.

    The tool's arguments are the named parameters of the view's ``mount()``
    after ``request``; annotate them, because the annotations become the
    schema the model sees.

    Args:
        server: The MCP server to add the tool to: an ``MCPServer``, or a
            ``FastMCP`` with version 1 of the ``mcp`` package.
        view: The ``LiveView`` class, or its dotted path.
        name: The tool's name. ``<name>_socket`` is registered too (app-only).
            When ``view`` declares ``@agent_action`` handlers (or ``agent_actions``
            lists handler names), ``<name>_act`` is also registered as a
            consent-gated model tool.
        description: What the tool shows; the model chooses it by this.
        title: The page's title. Defaults to ``name``.
        url: The path the view sees as its page's (``request.path``), and
            whose URL kwargs ``mount()`` receives.
        host: The host the view sees. Defaults to the first ``ALLOWED_HOSTS``
            entry that is not a wildcard, else ``localhost``.
        stylesheets: Static files to inline, for example ``["shop/app.css"]``.
            Relative ``url(...)`` references inside stylesheets are automatically
            bundled as data URIs when ``inline_static_assets=True``.
        get_user: Called with the MCP ``Context`` for every call; returns the
            Django user the view runs as (may be async). Without it the view
            runs anonymously. A server with more than one user must set it.
        poll_interval: Optional fallback seconds between polls for hosts without
            push/long-poll. Off by default.
        csp: Origins the page may reach beyond the default of none, as the MCP
            Apps ``csp`` object: ``{"resourceDomains": ["https://cdn..."]}``.
        max_connections: Views open at once per worker; more are refused.
        push: Enable push/streaming updates without polling via MCP resource
            subscriptions and event-driven wait calls. ``None`` (default)
            auto-detects ``tick_every``, ``live_queries``, ``LiveTaskMixin`` /
            ``@live_task``, and ``PresenceMixin`` on ``view``.
        inline_static_assets: Automatically rewrite relative ``/static/`` CSS
            links, images, ``srcset``, and CSS ``url(...)`` to data URIs /
            inline ``<style>`` blocks (default ``True``).
        max_inline_asset_bytes: Size ceiling per inlined asset in bytes
            (default 256 KiB).
        allowed_views: Additional ``LiveView`` classes or dotted paths reachable
            via ``dj-navigate`` / ``live_redirect``. Empty by default (only
            same-view ``dj-patch`` is permitted unless targets are allowlisted).
        allow_uploads: Allow chunked binary file uploads over the MCP bridge
            for views that configure ``self.allow_upload(...)`` (default ``True``).
        state_store: Explicit :class:`~djust.state_store.ViewStateStore` for
            multi-process session persistence; defaults to ``DJUST_STATE_STORE``.
        agent_actions: ``True`` (default) discovers ``@agent_action``-decorated
            handlers on ``view``; pass a sequence of handler names to opt them
            in explicitly, or ``False`` to disable model-driven actions.
        consent_timeout: Optional seconds ``<name>_act`` waits for the user to
            click Allow/Deny in the iframe before returning ``consent_required``.
    """
    from ._sdk import load_sdk

    sdk = load_sdk()
    Context = sdk.Context

    view_class, view_path = _resolve_and_validate_view(view)
    validated_allowed = [_resolve_and_validate_view(extra) for extra in allowed_views]

    hub = _hub_for(server)
    app = _App(
        view_class,
        view_path,
        name,
        title or name,
        url=url,
        host=host or _default_host(),
        stylesheets=stylesheets,
        get_user=get_user,
        poll_interval=poll_interval,
        max_connections=max_connections,
        hub=hub,
        push=push,
        inline_static_assets=inline_static_assets,
        max_inline_asset_bytes=max_inline_asset_bytes,
        allowed_views=validated_allowed,
        allow_uploads=allow_uploads,
        state_store=state_store,
        agent_actions=agent_actions,
        consent_timeout=consent_timeout,
    )
    hub.register_app(name, app)

    ui_resource: Dict[str, Any] = {"prefersBorder": True}
    if csp:
        ui_resource["csp"] = {key: list(origins) for key, origins in csp.items()}
    uri = app.resource_uri

    async def show(mcp_context: Any, **arguments: Any) -> str:
        try:
            return await app.text(mcp_context, arguments)
        except _Refused as exc:
            raise sdk.ToolError(str(exc)) from None

    context_parameter = inspect.Parameter(
        "mcp_context", inspect.Parameter.KEYWORD_ONLY, annotation=Context
    )
    # The MCP package builds the tool's schema from the signature, and finds the
    # context parameter from the annotations.
    setattr(
        show,
        "__signature__",
        inspect.Signature([context_parameter, *app.parameters], return_annotation=str),
    )
    show.__annotations__ = {"mcp_context": Context, "return": str}

    async def socket(
        mcp_context: Any,
        connection: str = "",
        frames: Sequence[str] = (),
        arguments: Optional[Dict[str, Any]] = None,
        close: bool = False,
        wait_ms: int = 0,
    ) -> str:
        try:
            reply = await app.socket(
                mcp_context,
                connection,
                frames,
                arguments or {},
                close,
                wait_ms=wait_ms,
            )
        except _Refused as exc:
            raise sdk.ToolError(str(exc)) from None
        return json.dumps(reply)

    socket.__annotations__ = {
        "mcp_context": Context,
        "connection": str,
        "frames": List[str],
        "arguments": Optional[Dict[str, Any]],
        "close": bool,
        "wait_ms": int,
        "return": str,
    }

    server.add_tool(
        show,
        name=name,
        title=title or None,
        description=description,
        meta={"ui": {"resourceUri": uri}},
        structured_output=False,
    )
    server.add_tool(
        socket,
        name=app.socket_tool,
        description="Used by the page %s shows. Not for the model." % name,
        meta={"ui": {"resourceUri": uri, "visibility": ["app"]}},
        structured_output=False,
    )

    if app.agent_actions:
        action_summary = ", ".join(
            "%s (scope=%s%s)"
            % (
                act_name,
                meta.scope,
                ", destructive" if meta.destructive else "",
            )
            for act_name, meta in sorted(app.agent_actions.items())
        )

        async def act(
            mcp_context: Any,
            connection: str,
            action: str,
            params: Optional[Dict[str, Any]] = None,
            reason: str = "",
            wait_for_consent: bool = False,
        ) -> str:
            return await app.act(
                mcp_context,
                connection,
                action,
                params or {},
                reason=reason,
                wait_for_consent=wait_for_consent,
            )

        act.__annotations__ = {
            "mcp_context": Context,
            "connection": str,
            "action": str,
            "params": Optional[Dict[str, Any]],
            "reason": str,
            "wait_for_consent": bool,
            "return": str,
        }
        server.add_tool(
            act,
            name=app.act_tool,
            title="%s Actions" % (title or name),
            description=(
                "Invoke a consent-gated action on an open %s view (ADR-005). "
                "Actions: read_context, %s."
            )
            % (name, action_summary),
            meta={
                "ui": {"resourceUri": uri},
                "djust": {
                    "consent": "adr-005",
                    "actions": {
                        act_name: {
                            "scope": meta.scope,
                            "destructive": meta.destructive,
                            "description": meta.description,
                        }
                        for act_name, meta in app.agent_actions.items()
                    },
                },
            },
            structured_output=False,
        )

    server.resource(
        uri,
        name=name,
        title=title or None,
        description=description,
        mime_type=APP_MIME_TYPE,
        meta={"ui": ui_resource},
    )(app.html)

    if hasattr(server, "get_context"):

        async def read_stream_v1(connection: str) -> str:
            ctx = server.get_context()
            return await app.read_stream(ctx, connection)

        stream_handler: Any = read_stream_v1
    else:

        async def read_stream_v2(connection: str, ctx: Any) -> str:
            return await app.read_stream(ctx, connection)

        read_stream_v2.__annotations__ = {"connection": str, "ctx": Context, "return": str}
        stream_handler = read_stream_v2

    server.resource(
        "ui://djust/%s/stream/{connection}" % name,
        name="%s_stream" % name,
        description="Live update stream for an open %s MCP App connection." % name,
        mime_type="application/json",
    )(stream_handler)
