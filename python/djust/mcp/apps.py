"""Serve a LiveView inside an AI chat client, as an MCP App (experimental).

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
  the consumer answered with. The view stays in the process that opened it; a
  call that reaches another one is handed over, or the view moves there
  (:mod:`djust.mcp._app_sessions`).

The view, its handlers and its template are unchanged, and events go through
the same authorization, validation and rate limits as on a web page::

    from mcp.server.mcpserver import MCPServer  # version 1: mcp.server.fastmcp.FastMCP
    from djust.mcp.apps import add_live_view

    server = MCPServer("shop")
    add_live_view(server, OrderBoard, name="show_orders",
                  description="Show the open orders.")
    server.run()

Experimental: names and behaviour may change in any release. See
``docs/website/guides/mcp-apps.md`` for what does not work yet.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import inspect
import json
import logging
import re
import secrets
import time
import weakref
from collections import deque
from dataclasses import asdict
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

from asgiref.sync import sync_to_async

from .._exposure_diagnostics import log_failure
from .._protocol import PROTOCOL_VERSION
from . import _app_actions
from ._app_assets import data_uris, inline_css_images, read_static, static_prefix
from ._app_actions import Action, Request, arguments_model, tool_parameters
from ._app_navigation import Page, target, view_at
from ._app_sessions import AppRecord, Call, answer, ask_holder

logger = logging.getLogger(__name__)

__all__ = ["add_live_view"]

#: The MIME type that marks an HTML resource as an MCP App.
APP_MIME_TYPE = "text/html;profile=mcp-app"

#: Client frames the bridge may carry as they are. ``mount_batch`` is left out;
#: navigation has frames of its own (:meth:`_App._navigate`), because the page
#: has no URL, and so do the chunks of an upload (:func:`_upload_chunk`).
_ALLOWED_FRAMES = frozenset(
    {"mount", "event", "request_html", "ping", "upload_register", "upload_resume"}
)

#: How long one tool call waits for the replies to the frames it carried. A
#: slower handler's reply is collected by the polls that follow.
_REPLY_TIMEOUT_S = 10.0
#: How long a call lingers after the last reply, for the frames that trail it.
_SETTLE_S = 0.01
#: The poll interval asked of the bridge while a reply or background work is due.
_PENDING_POLL_MS = 250
#: A connection nobody used for this long is closed. The client pings every
#: 30 s, so only a page that is gone (or suspended) reaches it.
_IDLE_TIMEOUT_S = 300.0
#: The longest a call stays open to wait for an update. Chat clients give up on
#: a call after a minute or so.
_MAX_WAIT_S = 25.0
#: After the first frame of an update, the time for the others to join it. Also
#: what keeps a busy view from causing a call for every frame.
_GATHER_S = 0.05
#: The poll interval for live updates where a chat client allows no open call.
_LIVE_POLL_MS = 2000
#: How long a reply waits for the save while the view is still working.
_BUSY_SAVE_WAIT_S = 0.1
#: Frames kept for a page that does not collect them, before it is closed.
_MAX_QUEUED_FRAMES = 1000

_ABNORMAL_CLOSE = 1006
#: The tab id of every app view. Its session holds one view, so one name does;
#: a fixed one finds the saved state again from any process.
_TAB = "mcp-app-view"

_REFUSAL = json.dumps(
    {
        "type": "error",
        "error": "This action is not available in an MCP App.",
        "code": "mcp_app_unavailable",
    }
)


#: The answer for a view that is not open (any more): the client reconnects.
_LOST: Dict[str, Any] = {"connection": "", "frames": [], "closed": _ABNORMAL_CLOSE, "poll": None}


def _to_bridge(action: str, **fields: Any) -> str:
    """A message the page's bridge acts on; the djust client does not see it."""
    return json.dumps({"type": "mcp_app", "do": action, **fields})


def _absolute(found: Union[Page, str], host: str) -> str:
    return found if isinstance(found, str) else "https://" + host + found.uri


def _upload_chunk(frame: Dict[str, Any]) -> Optional[bytes]:
    """The binary frame an ``upload_frame`` carries as Base64; ``None`` for
    anything but an upload's chunk, end or cancel.

    Other binary data must not pass: the consumer reads it as a message, and a
    mount in it would have escaped :meth:`_App._frame`.
    """
    from ..uploads import FRAME_CANCEL, FRAME_CHUNK, FRAME_COMPLETE, FRAME_HEADER_SIZE

    try:
        data = base64.b64decode(frame.get("data") or "", validate=True)
    except (TypeError, ValueError):
        return None
    if len(data) < FRAME_HEADER_SIZE:
        return None
    return data if data[0] in (FRAME_CHUNK, FRAME_COMPLETE, FRAME_CANCEL) else None


def _shown(value: Any) -> str:
    """An action's argument as its user reads it."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


class _Gone(Exception):
    """The view was closed, or its session ended, while a call was for it."""


class _Refused(ValueError):
    """A refusal whose message the chat client may see."""


class _Connection:
    """One in-process LiveView socket, driven by tool calls instead of a network."""

    def __init__(self, scope: Dict[str, Any], owner: Optional[str], page: Page) -> None:
        self.scope = scope
        self.owner = owner
        #: Where the page is, and where it was told to go next.
        self.page = page
        self.next_page: Optional[Page] = None
        #: Whether it went there, and the new view has not answered yet.
        self._moving = False
        #: Answers a call another process handed over; set by the app.
        self.on_call: Optional[Callable[[Dict[str, Any]], Any]] = None
        self._consumer: Any = None
        self.closed: Optional[int] = None
        self.last_used = time.monotonic()
        self._accepted = False
        #: Whether the page has its first render. Until then no call waits: one
        #: that did would hold up the mount in a client that queues calls.
        self.mounted = False
        self._inbox: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        #: Frames for the page: ``_first`` is the number of the oldest kept, and
        #: the first ``_taken`` of them are sent, but not known to have arrived.
        self._outbox: "deque[str]" = deque()
        self._first = 0
        self._taken = 0
        #: How often the view had moved when this process got it.
        self.epoch = 0
        #: The one call that waits for updates.
        self._listener: Any = None
        #: Whether another call came while one was open. A chat client that runs
        #: one call at a time would keep the page's answer behind the model's call.
        self.concurrent = False
        #: What the model asked for last, and the id it names this view by.
        self.request: Optional[Request] = None
        self.view_id = ""
        #: What each unanswered frame waits for, and since when; oldest first.
        self._awaiting: Dict[Any, float] = {}
        self._batches: Set[str] = set()
        self._changed = asyncio.Event()
        self._task: Optional["asyncio.Task[None]"] = None

    async def open(self) -> None:
        from ..websocket import LiveViewConsumer

        connection = self

        class AppConsumer(LiveViewConsumer):
            async def mcp_app_call(self, message: Dict[str, Any]) -> None:
                # Not awaited: the consumer handles one message at a time, and
                # the call is answered by the frames it handles next.
                if connection.on_call is not None:
                    connection.on_call(message)

        app = self._consumer = AppConsumer()
        self._inbox.put_nowait({"type": "websocket.connect"})
        # A context of its own, as a server gives each socket: nothing bound
        # for the MCP request that opened it leaks into the view.
        self._task = asyncio.get_running_loop().create_task(
            app(self.scope, self._receive, self._send), context=contextvars.Context()
        )
        self._task.add_done_callback(self._ended)
        await self._wait(lambda: self._accepted)

    def _ended(self, task: "asyncio.Task[None]") -> None:
        if not task.cancelled() and task.exception() is not None:
            # The exception may quote application state (ADR-038): name only its type.
            logger.error("MCP App connection failed: %s", type(task.exception()).__name__)
        if self.closed is None:
            self.closed = _ABNORMAL_CLOSE
        self._changed.set()

    async def _receive(self) -> Dict[str, Any]:
        """The consumer's next message. It asks once it has handled the last."""
        if self._inbox.empty() and self._awaiting.pop("upload", None) is not None:
            self._changed.set()
        return await self._inbox.get()

    async def _send(self, message: Dict[str, Any]) -> None:
        kind = message["type"]
        if kind == "websocket.accept":
            self._accepted = True
        elif kind == "websocket.close":
            self.closed = message.get("code") or 1000
            if self._moving:
                # The next view refused its user. A lost connection, to the
                # page: it connects again and shows the app's own view.
                self.closed = _ABNORMAL_CLOSE
        elif kind == "websocket.send" and message.get("text") is not None:
            text = message["text"]
            frame = json.loads(text)
            self._note_reply(frame)
            leave = [e for e in frame.get("effects") or () if e.get("kind") == "navigate"]
            if leave:  # the sandbox cannot load a page
                frame["effects"] = [e for e in frame["effects"] if e not in leave]
                text = json.dumps(frame)
            self._outbox.append(text)
            self._settle(frame)
            for effect in leave:
                found = target(self.page, self._host, str(effect.get("to", "")))
                if found is not None:
                    self._outbox.append(_to_bridge("open", url=_absolute(found, self._host)))
            if len(self._outbox) > _MAX_QUEUED_FRAMES:
                self.close()
        self._changed.set()

    def _note_reply(self, frame: Dict[str, Any]) -> None:
        """Track which awaited replies and background batches ``frame`` settles."""
        kind = frame.get("type")
        for effect in (frame, *(frame.get("effects") or ())):
            if effect.get("action") == "live_patch":
                self._patched(effect)
        if frame.get("event_name") == "url_change" or kind == "navigation":
            self._awaiting.pop("url_change", None)
        if frame.get("async_pending") and frame.get("async_batch"):
            self._batches.add(frame["async_batch"])
        elif kind == "async_complete":
            self._batches.discard(frame.get("async_batch", ""))
        if frame.get("ref") is not None:
            self._awaiting.pop(("event", frame["ref"]), None)
        elif kind == "pong":
            self._awaiting.pop("ping", None)
        elif kind == "error" and self._awaiting:
            # Names no request. Frames are answered in order: the oldest failed.
            del self._awaiting[next(iter(self._awaiting))]
        elif kind in ("mount", "render"):
            # A refused mount answers with a ``render`` that navigates.
            self._awaiting.pop("mount", None)
            self.mounted = True
            if kind == "mount":
                self._moving = False
        elif kind == "html_recovery":
            self._awaiting.pop("request_html", None)

    # -- what the model asks for -----------------------------------------------

    def ask(self, action: Action, params: Dict[str, Any]) -> Request:
        """Show the user a request, unless they see it already."""
        self.concurrent = self.concurrent or self._listener is not None
        last = self.request
        if last is not None and last.matches(action.name, params):
            if last.open or last.running or (last.result is not None and not last.told):
                return last
        if last is not None and (last.open or last.running):
            return Request(action.name, params, result=_app_actions.BUSY, shown="")
        request = self.request = Request(action.name, params)
        self.push(
            [
                _to_bridge(
                    "ask",
                    id=request.id,
                    title=action.title,
                    params=[[name, _shown(value)] for name, value in params.items()],
                )
            ]
        )
        self._changed.set()
        return request

    def decide(self, answer: Mapping[str, Any], *, here: bool) -> Optional[Dict[str, Any]]:
        """Note the user's answer. Returns the event to run when they approved.

        ``here``: whether the page still shows the view that was asked for.
        """
        request = self.request
        if request is None or request.id != answer.get("id") or not request.open:
            # Too late, or asked by a process that is gone.
            if request is None or request.id != answer.get("id") or request.expired:
                self.push([_to_bridge("settled", id=answer.get("id"), text=_app_actions.EXPIRED)])
            return None
        if not here:
            self._finish(request, _app_actions.MOVED)
            return None
        # An audit line, without the arguments: they are application data.
        approved = answer.get("approved") is True
        logger.info("MCP App action %s %s", request.action, "approved" if approved else "declined")
        if not approved:
            self._finish(request, _app_actions.DECLINED)
            return None
        request.running = True
        return {
            "type": "event",
            "event": request.action,
            "params": dict(request.params),
            "ref": request.ref,
        }

    def _settle(self, frame: Dict[str, Any]) -> None:
        """Note what came of the action that runs, if ``frame`` says so."""
        request = self.request
        if request is None or not request.running or ("event", request.ref) in self._awaiting:
            return
        if frame.get("ref") == request.ref and frame.get("type") in ("render", "noop"):
            self._finish(request, _app_actions.APPROVED)
        else:
            reason = str(frame.get("error") or frame.get("message") or "it was refused")
            self._finish(request, _app_actions.FAILED % reason)

    def _finish(self, request: Request, result: str) -> None:
        request.ran, request.running = request.running, False
        request.result = result
        self.push(
            [
                _to_bridge(
                    "settled", id=request.id, text=result, ran=request.ran, late=not request.waiting
                )
            ]
        )
        self._changed.set()

    async def outcome(self, request: Request) -> str:
        """What the model is told about ``request``, once there is something to tell."""
        request.waiting += 1
        try:
            if self.concurrent:
                await self._wait(lambda: request.result is not None, _app_actions.ANSWER_WAIT_S)
            if request.result == _app_actions.APPROVED:
                await self._wait(lambda: request.shown is not None, _app_actions.SHOWN_WAIT_S)
        finally:
            request.waiting -= 1
        request.told = request.told or request.result is not None
        if self.closed is not None and request.result is None:
            return _app_actions.CUT_OFF if request.running else _app_actions.CLOSED
        return request.answer()

    @property
    def _host(self) -> str:
        return dict(self.scope["headers"])[b"host"].decode("ascii")

    def _patched(self, effect: Dict[str, Any]) -> None:
        """The view gave its page another URL (``live_patch``)."""
        params = effect.get("params")
        found = target(
            self.page,
            self._host,
            effect.get("path") or self.page.url,
            merge=params is None and not effect.get("path"),
            params=params,
        )
        if isinstance(found, Page):
            self.page = found

    async def _wait(self, done: Callable[[], bool], timeout: float = _REPLY_TIMEOUT_S) -> None:
        deadline = time.monotonic() + timeout
        while not done() and self.closed is None:
            self._changed.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except asyncio.TimeoutError:
                return

    async def exchange(self, frames: Sequence[Dict[str, Any]]) -> None:
        """Deliver ``frames`` and wait for their replies."""
        now = self.last_used = time.monotonic()
        for key, since in list(self._awaiting.items()):
            if now - since > _IDLE_TIMEOUT_S:  # never answered: stop polling for it
                del self._awaiting[key]
        for frame in frames:
            kind = frame["type"]
            if kind.startswith("upload_"):
                # Not every one is answered: wait until all are handled.
                self._awaiting["upload"] = now
                if kind == "upload_frame":
                    self._inbox.put_nowait({"type": "websocket.receive", "bytes": frame["data"]})
                    continue
            elif kind == "live_redirect_mount":
                self._awaiting["mount"] = now
                self._moving = True
            elif kind != "event":
                self._awaiting[kind] = now
            elif frame.get("ref") is not None:
                self._awaiting[("event", frame["ref"])] = now
            self._inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})
        if frames:
            await self._wait(lambda: not self._awaiting)
            await asyncio.sleep(_SETTLE_S)
        self.last_used = time.monotonic()

    @property
    def channel(self) -> str:
        """The channel-layer name this connection is reached by; "" without a layer."""
        return getattr(self._consumer, "channel_name", None) or ""

    async def save_view(self) -> None:
        """Store the view's unsaved state: the next call may reach another process."""
        runtime = getattr(self._consumer, "_runtime", None)
        if runtime is None or self.closed is not None:
            return
        # Background work may occupy the thread the save needs: the page is not
        # kept waiting for it, and the save follows.
        saving = _in_background(runtime.flush_state())
        await asyncio.wait({saving}, timeout=_BUSY_SAVE_WAIT_S if self.busy else None)

    async def restore(self, mount: Dict[str, Any]) -> bool:
        """Mount the view from its saved state, for a page that shows it already.

        The page gets the new render as a recovery frame, which it morphs into
        what it shows: this view's patches do not apply to the old one's.
        """
        await self.exchange([mount])
        for raw in self.discard():
            frame = json.loads(raw)
            if frame.get("type") == "mount" and self.closed is None:
                recovery = {"type": "html_recovery", "html": frame.get("html") or ""}
                recovery["version"] = frame.get("version")
                if frame.get("parameter_contracts") is not None:
                    recovery["parameter_contracts"] = frame["parameter_contracts"]
                    recovery["parameter_contract_view"] = frame.get("view")
                self._outbox.append(json.dumps(recovery))
                return True
        return False

    async def listen(self, timeout: float) -> str:
        """Wait for a frame to send. Returns what ended the wait: ``frames``,
        ``call`` (another call came for this view) or ``timeout``."""
        listener = self._listener = object()
        await self._wait(lambda: self.pending or self._listener is not listener, timeout)
        self.last_used = time.monotonic()
        if self._listener is not listener:
            return "call"
        self._listener = None
        if not self.pending:
            return "timeout"
        await asyncio.sleep(_GATHER_S)
        return "frames"

    def interrupt(self) -> None:
        """Let the waiting call answer: there is a newer one."""
        self.concurrent = self.concurrent or self._listener is not None
        self._listener = None
        self._changed.set()

    @property
    def pending(self) -> bool:
        return len(self._outbox) > self._taken

    def push(self, frames: Sequence[str]) -> None:
        self._outbox.extend(frames)

    def seen(self, seen: Sequence[int], resend: bool) -> None:
        """Note what the page has; with ``resend``, send the rest again."""
        epoch, count = seen if len(seen) == 2 else (-1, 0)
        if epoch == self.epoch:
            for _ in range(min(count - self._first, self._taken)):
                self._outbox.popleft()
                self._first += 1
                self._taken -= 1
        if resend:
            self._taken = 0

    def take(self) -> Tuple[int, List[str]]:
        """The frames not sent yet, and the number of the first."""
        first = self._first + self._taken
        frames = list(self._outbox)[self._taken :]
        self._taken = len(self._outbox)
        return first, frames

    def discard(self) -> List[str]:
        """Every frame, none of which the page is to get."""
        frames = list(self._outbox)
        self._outbox.clear()
        self._first = self._taken = 0
        return frames

    @property
    def busy(self) -> bool:
        # Of a view that handles its events side by side: turns still to run.
        lane = getattr(self._consumer, "_lane", None)
        return bool(self._awaiting or self._batches or (lane is not None and lane.busy()))

    def close(self) -> None:
        """Disconnect as a closed browser tab does: the view's cleanup runs."""
        if self.closed is None:
            self.closed = 1000
        self._inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        self._changed.set()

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
    """The text of a static file."""
    content = read_static(name)
    if content is None:
        raise ValueError("static file %r not found" % name)
    return content.decode("utf-8")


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


def _session_for(user: Any, session_key: str) -> Tuple[Any, Any]:
    return _stored_session(session_key) if session_key else _open_session(user)


def _stored_session(key: str) -> Tuple[Any, Any]:
    """The session of an open view, and the user it holds now; no session when
    it is gone (logged out, expired)."""
    from types import SimpleNamespace

    from django.contrib.auth import get_user

    from ..utils import get_session_store_class

    session = get_session_store_class()(key)
    if not session.exists(key):
        return None, None
    return session, get_user(SimpleNamespace(session=session))


def _owner_of(user: Any) -> Optional[str]:
    return None if user.pk is None else str(user.pk)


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
        live_updates: bool = False,
        views: Optional[Mapping[type, str]] = None,
        actions: Sequence[Action] = (),
    ) -> None:
        #: The views this app may show, and the path each is mounted by.
        self.views = {**(views or {}), view_class: view_path}
        self.live_updates = live_updates
        self.view_path = view_path
        self.socket_tool = "%s_socket" % name
        self.title = title
        self.url = url
        self.host = host
        self.stylesheets = stylesheets
        self.get_user = get_user
        self.poll_ms = int(poll_interval * 1000) if poll_interval else None
        if live_updates and self.poll_ms is None:
            self.poll_ms = _LIVE_POLL_MS
        self.max_connections = max_connections
        self.parameters = tool_parameters(getattr(view_class, "mount"), skip=2)  # self, request
        self._arguments = arguments_model("MountArguments", self.parameters)
        self.actions = {action.name: action for action in actions}
        self._connections: Dict[str, _Connection] = {}
        self._opening = 0
        #: One call at a time for each connection, whichever process it came to.
        self._locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
            weakref.WeakValueDictionary()
        )
        #: What the shared records of this app's views are kept under.
        self._record_scope = "%s:%s" % (self.socket_tool, view_path)

    # -- the tool's arguments, taken from the view's mount() ----------------

    def mount_params(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        """Validated mount parameters, shaped like a page's query parameters.

        ``None`` is left out, so ``mount()``'s own default applies.
        """
        params = self._arguments.model_validate(dict(arguments)).model_dump(mode="json")
        for key, value in params.items():
            if isinstance(value, (list, dict)):
                raise _Refused("argument %r must be a single value" % key)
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

    async def connect(self, context: Any, arguments: Mapping[str, Any]) -> _Connection:
        """A new view, with a session of its own."""
        params = self.mount_params(arguments)
        user = await self._user(context)
        return await self._connect(
            _owner_of(user),
            Page(self.view_path, self.url, params),
            lambda: _open_session(user),
            new_session=True,
        )

    async def _connect(
        self,
        owner: Optional[str],
        page: Page,
        open_session: Callable[[], Tuple[Any, Any]],
        *,
        user: Any = None,
        session_key: str = "",
    ) -> _Connection:
        """Open a socket, in a new session of ``user`` or in the stored one."""
        self._expire()
        if len(self._connections) + self._opening >= self.max_connections:
            raise _Refused("too many open views; close one and try again")
        self._opening += 1
        try:
            session, principal = await sync_to_async(_session_for)(user, session_key)
            if session is None:
                raise _Gone()
            host = self.host.encode("ascii")
            scope = {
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
            connection = _Connection(scope, owner, page)
            try:
                await connection.open()
            except BaseException:
                self._disconnect(connection, delete=not session_key)
                raise
        finally:
            self._opening -= 1
        return connection

    def _disconnect(
        self, connection: _Connection, key: str = "", *, delete: bool = True
    ) -> "asyncio.Task[None]":
        """Close ``connection`` and delete the session made for it.

        With ``key``, that of a shared view, also its record; both only while
        this process still holds the view. A task of its own, so a cancelled
        tool call does not cut it short.
        """

        def forget() -> None:
            if key:
                record = AppRecord.load_record(self._record_scope, key)
                if record is not None and record.holder != connection.channel:
                    return  # moved to another process, which uses the session
                if record is not None:
                    record.delete()
                if connection.view_id:
                    AppRecord.unname(self._record_scope, connection.view_id, key)
            connection.scope["session"].delete()

        async def disconnect() -> None:
            connection.on_call = None
            connection.close()
            await connection.finished()
            if delete:
                await sync_to_async(forget)()

        task = asyncio.get_running_loop().create_task(disconnect())
        _closing.add(task)
        task.add_done_callback(_closed)
        return task

    def _drop(self, key: str) -> "Optional[asyncio.Task[None]]":
        connection = self._connections.pop(key, None)
        return None if connection is None else self._disconnect(connection, key)

    def _keep(self, key: str, connection: _Connection) -> None:
        self._connections[key] = connection
        connection.on_call = lambda call: _in_background(self._answer(key, connection, call))
        self._watch(key)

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

    # -- one view, several processes -------------------------------------------

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def _record(self, key: str) -> Optional[AppRecord]:
        return await sync_to_async(AppRecord.load_record)(self._record_scope, key)

    async def _answer(self, key: str, connection: _Connection, message: Dict[str, Any]) -> None:
        """Run a call another process handed over, if this one still holds the view."""
        async with self._lock(key):
            record = await self._record(key)
            if (
                message.get("connection") != key
                or self._connections.get(key) is not connection
                or record is None
                or record.holder != connection.channel
            ):
                return  # the other process waits, then takes the view over
            await answer(message)
            call = Call(**message["call"])
            reply = None
            try:
                reply = await self._run(key, connection, record, call)
            except Exception as exc:
                log_failure(logger, exc, "MCP App call failed", traceback=True)
                await answer(message, reply="null")
                return
        reply = reply or await self._reply(key, connection, call)
        await answer(message, reply=json.dumps(reply))

    async def _take_over(self, key: str, record: AppRecord, frames: Sequence[str]) -> _Connection:
        """Hold the view here from now on, in the state it was last saved."""
        stale = self._connections.pop(key, None)
        if stale is not None:  # held here once, moved, and now comes back
            await asyncio.shield(self._disconnect(stale, delete=False))
        connection = await self._connect(
            record.owner,
            Page(**record.page),
            lambda: _stored_session(record.session_key),
            new_session=False,
        )
        try:
            if not await sync_to_async(record.update_record)(
                holder=connection.channel, epoch=record.epoch + 1
            ):
                raise _Gone()
            connection.epoch = record.epoch
            connection.discard()  # the page had its greeting from the first holder
            # A page that mounts now shows nothing yet, so nothing to restore.
            if not (frames and json.loads(frames[0]).get("type") == "mount"):
                mount = {"type": "mount", "protocol": PROTOCOL_VERSION, "reconnect": True}
                if record.timezone:
                    mount["client_timezone"] = record.timezone
                if not await connection.restore({**mount, **self._mount_fields(connection)}):
                    raise _Gone()
        except BaseException:
            self._disconnect(connection, delete=False)
            raise
        self._keep(key, connection)
        return connection

    # -- the tools -----------------------------------------------------------

    def _checked(
        self, frames: Sequence[str], connection: _Connection
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """The frames to deliver, and what to tell the page about the others."""
        deliver: List[Dict[str, Any]] = []
        tell: List[str] = []
        for raw in frames:
            frame = json.loads(raw)
            if not isinstance(frame, dict):
                raise ValueError("a frame must be an object")
            checked = self._frame(frame, connection, tell)
            if checked is not None:
                deliver.append(checked)
        return deliver, tell

    def _frame(
        self, frame: Dict[str, Any], connection: _Connection, tell: List[str]
    ) -> Optional[Dict[str, Any]]:
        """A client frame, held to this app's views and arguments; ``None`` for
        one that is not for the view."""
        kind = frame.get("type")
        if kind == "navigate":
            return self._navigate(frame, connection, tell)
        if kind == "action_answer" and self.actions:
            return connection.decide(frame, here=connection.page.view == self.view_path)
        if kind == "action_shown" and self.actions:
            if connection.request is not None and connection.request.id == frame.get("id"):
                connection.request.note_page(frame.get("text"))
            return None
        if kind == "view_id" and self.actions:
            # One for each connection: each is a row in the session store.
            if not connection.view_id and _app_actions.is_view_id(frame.get("id")):
                connection.view_id = frame["id"]
            return None
        if kind == "upload_frame":
            data = _upload_chunk(frame)
            if data is not None:
                return {"type": kind, "data": data}
        moving = kind == "live_redirect_mount" and connection.next_page is not None
        if not (moving or kind in _ALLOWED_FRAMES) or frame.get("target_id") is not None:
            # Refused as the consumer refuses a message, not by failing the call:
            # the page would take that for a lost connection and mount again.
            tell.append(_REFUSAL)
            return None
        if connection.next_page is not None and moving:
            # Where to was decided when the page asked, whatever it says here.
            connection.page, connection.next_page = connection.next_page, None
        if moving or kind == "mount":
            # The page names neither the view nor its URL, and its arguments
            # are those the connection was opened with, validated as the
            # model's are: it reaches only what the model's tool could show,
            # and the views this app lists.
            frame.update(self._mount_fields(connection))
        return frame

    def _navigate(
        self, frame: Dict[str, Any], connection: _Connection, tell: List[str]
    ) -> Optional[Dict[str, Any]]:
        """Follow a link: a new URL for the view shown, another view of this
        app, or a page that opens outside the chat."""
        how, page = frame.get("how"), connection.page
        found = target(
            page,
            self.host,
            str(frame.get("to", "")),
            merge=how == "patch",
            params=frame.get("params"),
        )
        if found is None:
            return None
        if isinstance(found, Page) and how != "open":
            shown = view_at(found.url)
            # "/" by default, a URL that need not lead to the view in the project.
            stays = found.url == page.url or (
                shown is not None and self.views.get(shown) == page.view
            )
            if stays and how != "redirect":
                connection.page = found
                return {"type": "url_change", "params": found.params, "uri": found.uri}
            path = page.view if stays or shown is None else self.views.get(shown)
            if stays or (shown is not None and path is not None):
                connection.next_page = Page(path or page.view, found.url, found.params)
                tell.append(_to_bridge("mount", **asdict(connection.next_page)))
                return None
        tell.append(_to_bridge("open", url=_absolute(found, self.host)))
        return None

    def _mount_fields(self, connection: _Connection) -> Dict[str, Any]:
        return {**asdict(connection.page), "tab": _TAB}

    async def socket(
        self, context: Any, connection: str, call: Call, arguments: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """One bridge call: open, exchange frames, wait for updates or close."""
        call.wait = max(0, min(call.wait, int(_MAX_WAIT_S * 1000)))
        if not connection:
            connection = await self._open(context, arguments)
        return await self._call(context, connection, call)

    async def _call(self, context: Any, connection: str, call: Call) -> Dict[str, Any]:
        """Have a call answered by the process that holds the view."""
        # Read on every call: a view closed in any process is closed here.
        record = await self._record(connection)
        if record is None:
            self._drop(connection)
        if record is None or record.owner != _owner_of(await self._user(context)):
            return dict(_LOST)
        if not self._holds(connection, record):
            reply = await ask_holder(record.holder, connection, call)
            if reply is not None:
                return reply
        async with self._lock(connection):
            # Again: another call may have moved the view here meanwhile.
            record = await self._record(connection)
            if record is None:
                return dict(_LOST)
            if not self._holds(connection, record):
                if call.close:
                    await sync_to_async(self._forget)(record)
                    return dict(_LOST, closed=1000)
                try:
                    await self._take_over(connection, record, call.frames)
                except _Gone:
                    return dict(_LOST)
            current = self._connections[connection]
            reply = await self._run(connection, current, record, call)
        return reply or await self._reply(connection, current, call)

    def _holds(self, key: str, record: AppRecord) -> bool:
        current = self._connections.get(key)
        return current is not None and current.channel == record.holder

    async def assets(self, context: Any, connection: str, urls: Sequence[str]) -> Dict[str, Any]:
        """The static files an open view's page is about to show."""
        record = await self._record(connection)
        if record is None or record.owner != _owner_of(await self._user(context)):
            return {"assets": {}}
        return {"assets": await sync_to_async(data_uris)(urls)}

    async def _open(self, context: Any, arguments: Mapping[str, Any]) -> str:
        opened = await self.connect(context, arguments)
        key = secrets.token_urlsafe(24)
        data = {
            "owner": opened.owner,
            "page": asdict(opened.page),
            "session": opened.scope["session"].session_key,
            "holder": opened.channel,
        }
        try:
            await sync_to_async(AppRecord.create_record)(self._record_scope, key, data)
        except BaseException:
            self._disconnect(opened)
            raise
        self._keep(key, opened)
        return key

    @staticmethod
    def _forget(record: AppRecord) -> None:
        """Close a view whose holder is out of reach."""
        session, _ = _stored_session(record.session_key)
        if session is not None:
            session.delete()
        record.delete()

    async def _run(
        self, key: str, current: _Connection, record: AppRecord, call: Call
    ) -> Optional[Dict[str, Any]]:
        """Deliver a call's frames, in the process that holds the view. Returns
        the reply when the call closed it."""
        if call.action:
            return self._ask(current, call.action)
        current.interrupt()
        if call.close:
            dropped = self._drop(key)
            if dropped is not None:
                await asyncio.shield(dropped)
            return dict(_LOST, closed=1000)
        current.seen(call.seen, call.resend)
        view_id = current.view_id
        checked, tell = self._checked(call.frames, current)
        if current.view_id != view_id:
            await sync_to_async(AppRecord.name_view)(
                self._record_scope, current.view_id, key, current.owner
            )
        await current.exchange(checked)
        current.push(tell)
        await current.save_view()
        for frame in checked:
            timezone = frame.get("client_timezone")
            if frame["type"] == "mount" and timezone != record.timezone:
                if isinstance(timezone, str) and len(timezone) <= 64:
                    await sync_to_async(record.update_record)(timezone=timezone)
        if asdict(current.page) != record.page:
            await sync_to_async(record.update_record)(page=asdict(current.page))
        return None

    async def _reply(self, key: str, current: _Connection, call: Call) -> Dict[str, Any]:
        """The reply to a call, once there is one: outside the connection's
        lock, so that the page's next call does not wait for this one."""
        if call.action:
            assert current.request is not None  # nosec B101 - _run made it
            return {"answer": await current.outcome(current.request)}
        ended = ""
        if call.wait:
            ended = await current.listen(call.wait / 1000)
            await current.save_view()
        first, frames = current.take()
        result = {
            "connection": key,
            "epoch": current.epoch,
            "first": first,
            "frames": frames,
            "closed": current.closed,
            "poll": _PENDING_POLL_MS if current.busy else self.poll_ms,
            "wait": current.mounted and (current.busy or self.live_updates),
            "ended": ended,
        }
        if current.closed is not None and self._connections.get(key) is current:
            dropped = self._drop(key)
            if dropped is not None:  # its record is gone before the page calls again
                await asyncio.shield(dropped)
        return result

    # -- what the model asks for -----------------------------------------------

    def _ask(self, current: _Connection, asked: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Ask the page's user. Returns the answer when there is nothing to wait for."""
        if current.page.view != self.view_path:
            return {"answer": _app_actions.MOVED}
        request = current.ask(self.actions[asked["name"]], dict(asked["params"]))
        return None if request is current.request else {"answer": request.answer()}

    async def act(self, context: Any, view_id: str, name: str, arguments: Mapping[str, Any]) -> str:
        """The model's call of an action: ask the user of the open view."""
        params = self.actions[name].params(arguments)
        owner = _owner_of(await self._user(context))
        connection = None
        if _app_actions.is_view_id(view_id):
            connection = await sync_to_async(AppRecord.view_named)(
                self._record_scope, view_id, owner
            )
        # One message for a view that is closed and one that is someone else's.
        if connection is None:
            raise _Refused(_app_actions.NOT_OPEN)
        call = Call(
            wait=int((_app_actions.ANSWER_WAIT_S + _app_actions.SHOWN_WAIT_S) * 1000),
            action={"name": name, "params": params},
        )
        try:
            reply = await self._call(context, connection, call)
        except RuntimeError:
            raise _Refused(
                "the server process of that view stopped; look at the page before asking again"
            ) from None
        if "answer" not in reply:
            raise _Refused(_app_actions.NOT_OPEN)
        return str(reply["answer"])

    async def text(self, context: Any, arguments: Mapping[str, Any]) -> str:
        """The view's first render as text: what the model reads, and all a
        client without MCP Apps shows."""
        connection = await self.connect(context, arguments)
        try:
            await connection.exchange(
                [
                    {
                        "type": "mount",
                        "protocol": PROTOCOL_VERSION,
                        **self._mount_fields(connection),
                        "tab": "",  # nobody comes back to it: its state is not saved
                    }
                ]
            )
            for raw in connection.discard():
                frame = json.loads(raw)
                if frame.get("type") == "mount":
                    return _html_text(frame.get("html") or "") or self.title
        finally:
            await asyncio.shield(self._disconnect(connection))
        raise _Refused("the view could not be shown (it may need a signed-in user)")

    def html(self) -> str:
        """The app's page: no data in it, so a host may fetch and cache it."""
        from django.utils.html import escape, json_script

        styles = "\n".join(inline_css_images(_static_text(name), name) for name in self.stylesheets)
        config = {
            "socketTool": self.socket_tool,
            "staticUrl": static_prefix(),
            "origin": "https://" + self.host,
            "actions": bool(self.actions),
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


#: Tasks in progress: the event loop keeps only weak references to them.
_closing: Set["asyncio.Task[None]"] = set()


def _in_background(coroutine: Any) -> "asyncio.Task[Any]":
    task = asyncio.get_running_loop().create_task(coroutine)
    _closing.add(task)
    task.add_done_callback(_closed)
    return task


def _closed(task: "asyncio.Task[None]") -> None:
    _closing.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("MCP App task failed: %s", type(task.exception()).__name__)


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
    live_updates: Optional[bool] = None,
    views: Sequence[Union[str, type]] = (),
    actions: Sequence[str] = (),
) -> None:
    """Publish ``view`` on ``server`` as a tool that shows it in the chat.

    The tool's arguments are the named parameters of the view's ``mount()``
    after ``request``; annotate them, because the annotations become the
    schema the model sees. Each must be a single value (no lists).

    A view is held by the process that opened it, like a WebSocket view. The
    MCP server may run as several processes that share the session store and the
    ``SECRET_KEY``; give them a shared channel layer (Redis) too, so that a call
    reaches the process holding the view instead of moving the view.

    Args:
        server: The MCP server to add the tool to: an ``MCPServer``, or a
            ``FastMCP`` with version 1 of the ``mcp`` package.
        view: The ``LiveView`` class, or its dotted path.
        name: The tool's name. ``<name>_socket`` is registered too: the
            app-only tool the shown page talks to.
        description: What the tool shows; the model chooses it by this.
        title: The page's title. Defaults to ``name``.
        url: The path the view sees as its page's (``request.path``), and
            whose URL kwargs ``mount()`` receives.
        host: The host the view sees. Defaults to the first ``ALLOWED_HOSTS``
            entry that is not a wildcard, else ``localhost``.
        stylesheets: Static files to inline, for example ``["shop/app.css"]``.
            The sandbox does not load the page's own ``<link>`` tags.
        get_user: Called with the MCP ``Context`` for every call; returns the
            Django user the view runs as (may be async). Without it the view
            runs anonymously. A server with more than one user must set it.
        poll_interval: Seconds between polls for updates the page did not ask
            for. With ``live_updates``, used only in a chat client that does
            not let a page make a call while another is open (2 by default).
        csp: Origins the page may reach beyond the default of none, as the MCP
            Apps ``csp`` object: ``{"resourceDomains": ["https://cdn..."]}``.
        max_connections: Views open at once; more are refused.
        live_updates: Show updates the page did not ask for (``tick_every``,
            ``push_to_view``, presence, live queries) as they happen: the page
            keeps one tool call open. By default on for a view that sets
            ``tick_every`` or ``live_queries``. Updates from background work
            started by an event always arrive this way.
        views: Other LiveViews the page may move to, by a link or
            ``live_redirect``, each at its URL in the project. A link to
            anything else opens outside the chat.
        actions: Names of ``view``'s event handlers that the model may ask for.
            Each becomes a tool. The page shows its user what is asked, with
            the arguments, and the handler runs only when they approve. Turns
            ``live_updates`` on.
    """
    from django.utils.module_loading import import_string

    from ..live_view import LiveView
    from ..security.mount import resolve_view_class
    from ._sdk import load_sdk

    from mcp.types import ToolAnnotations

    sdk = load_sdk()
    Context = sdk.Context

    def mountable(view: Union[str, type]) -> Tuple[type, str]:
        view_class = import_string(view) if isinstance(view, str) else view
        if not (isinstance(view_class, type) and issubclass(view_class, LiveView)):
            raise TypeError("view must be a LiveView class or the dotted path of one")
        path = (
            view
            if isinstance(view, str)
            else "%s.%s" % (view_class.__module__, view_class.__qualname__)
        )
        # The mount frame names the view by path, through the same allowlist.
        if resolve_view_class(path).view_class is not view_class:
            raise ValueError(
                "%s cannot be mounted by its path; define it at module level in an "
                "installed app, or list its module in LIVEVIEW_ALLOWED_MODULES" % path
            )
        return view_class, path

    view_class, view_path = mountable(view)
    shown_views = dict(mountable(shown) for shown in (view, *views))
    offered = [Action(view_class, action) for action in actions]
    if offered and live_updates is None:
        live_updates = True
    elif offered and not live_updates and not poll_interval:
        raise ValueError("actions need live_updates or a poll_interval: the page must be asked")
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
        live_updates=any(shown.tick_every or shown.live_queries for shown in shown_views)
        if live_updates is None
        else live_updates,
        views=shown_views,
        actions=offered,
    )

    ui_resource: Dict[str, Any] = {"prefersBorder": True}
    if csp:
        ui_resource["csp"] = {key: list(origins) for key, origins in csp.items()}
    uri = "ui://djust/%s" % name

    async def show(mcp_context: Any, **arguments: Any) -> str:
        try:
            text = await app.text(mcp_context, arguments)
        except _Refused as exc:
            raise sdk.ToolError(str(exc)) from None
        if app.actions:  # the page reads the first line too, and answers to that id
            text = "%s\n\n%s" % (_app_actions.VIEW_ID_LINE % _app_actions.new_view_id(), text)
        return text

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
        seen: Sequence[int] = (),
        resend: bool = False,
        wait: int = 0,
        assets: Sequence[str] = (),
    ) -> str:
        if assets:
            return json.dumps(await app.assets(mcp_context, connection, assets))
        call = Call(list(frames), close, list(seen), resend, wait)
        try:
            reply = await app.socket(mcp_context, connection, call, arguments or {})
        except _Refused as exc:
            raise sdk.ToolError(str(exc)) from None
        return json.dumps(reply)

    socket.__annotations__ = {
        "mcp_context": Context,
        "connection": str,
        "frames": List[str],
        "arguments": Optional[Dict[str, Any]],
        "close": bool,
        "seen": List[int],
        "resend": bool,
        "wait": int,
        "assets": List[str],
        "return": str,
    }

    def tool_for(action: Action) -> Any:
        async def act(mcp_context: Any, view_id: str, **arguments: Any) -> str:
            try:
                return await app.act(mcp_context, view_id, action.name, arguments)
            except _Refused as exc:
                raise sdk.ToolError(str(exc)) from None

        named = inspect.Parameter("view_id", inspect.Parameter.KEYWORD_ONLY, annotation=str)
        parameters = [context_parameter, named, *action.parameters]
        setattr(act, "__signature__", inspect.Signature(parameters, return_annotation=str))
        act.__annotations__ = {"mcp_context": Context, "view_id": str, "return": str}
        return act

    for action in offered:
        server.add_tool(
            tool_for(action),
            name="%s_%s" % (name, action.name),
            title=action.title,
            description=(
                "%s\n\nAsks the user in the page that %s shows, and runs only if they approve "
                "there. view_id: the id in the first line of that tool's result."
                % (action.description or action.title + ".", name)
            ).strip(),
            annotations=ToolAnnotations.model_validate(
                {"readOnlyHint": False, "destructiveHint": True}
            ),
            structured_output=False,
        )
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
    server.resource(
        uri,
        name=name,
        title=title or None,
        description=description,
        mime_type=APP_MIME_TYPE,
        meta={"ui": ui_resource},
    )(app.html)
