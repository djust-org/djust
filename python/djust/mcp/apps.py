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
  an ordinary :class:`~djust.websocket.LiveViewConsumer` in this process and
  returns the frames the consumer answered with.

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
import contextvars
import inspect
import json
import logging
import re
import secrets
import time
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

from asgiref.sync import sync_to_async

from djust._internal.exposure.diagnostics import log_failure
from djust._internal.transport.protocol import PROTOCOL_VERSION

logger = logging.getLogger(__name__)

__all__ = ["add_live_view"]

#: The MIME type that marks an HTML resource as an MCP App.
APP_MIME_TYPE = "text/html;profile=mcp-app"

#: Client frames the bridge may carry. Navigation, ``mount_batch`` and uploads
#: are left out: the sandbox has no page URL, and the tool serves one view.
_ALLOWED_FRAMES = frozenset({"mount", "event", "request_html", "ping"})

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


class _Connection:
    """One in-process LiveView socket, driven by tool calls instead of a network."""

    def __init__(self, scope: Dict[str, Any], owner: Any, params: Dict[str, Any]) -> None:
        self.scope = scope
        self.owner = owner
        self.params = params
        self.closed: Optional[int] = None
        self.last_used = time.monotonic()
        self._accepted = False
        self._inbox: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._outbox: "deque[str]" = deque()
        #: What each unanswered frame waits for, and since when; oldest first.
        self._awaiting: Dict[Any, float] = {}
        self._batches: Set[str] = set()
        self._changed = asyncio.Event()
        self._task: Optional["asyncio.Task[None]"] = None

    async def open(self) -> None:
        from ..websocket import LiveViewConsumer

        app = LiveViewConsumer.as_asgi()
        self._inbox.put_nowait({"type": "websocket.connect"})
        # A context of its own, as a server gives each socket: nothing bound
        # for the MCP request that opened it leaks into the view.
        self._task = asyncio.get_running_loop().create_task(
            app(self.scope, self._inbox.get, self._send), context=contextvars.Context()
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
        self._changed.set()

    def _note_reply(self, frame: Dict[str, Any]) -> None:
        """Track which awaited replies and background batches ``frame`` settles."""
        kind = frame.get("type")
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
        elif kind == "html_recovery":
            self._awaiting.pop("request_html", None)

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

    async def exchange(self, frames: Sequence[Dict[str, Any]]) -> None:
        """Deliver ``frames`` and wait for their replies."""
        now = self.last_used = time.monotonic()
        for key, since in list(self._awaiting.items()):
            if now - since > _IDLE_TIMEOUT_S:  # never answered: stop polling for it
                del self._awaiting[key]
        for frame in frames:
            kind = frame["type"]
            if kind != "event":
                self._awaiting[kind] = now
            elif frame.get("ref") is not None:
                self._awaiting[("event", frame["ref"])] = now
            self._inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})
        if frames:
            await self._wait(lambda: not self._awaiting)
            await asyncio.sleep(_SETTLE_S)
        self.last_used = time.monotonic()

    def take(self) -> List[str]:
        frames = list(self._outbox)
        self._outbox.clear()
        return frames

    @property
    def busy(self) -> bool:
        return bool(self._awaiting or self._batches)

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


def _delete_session(session: Any) -> None:
    session.delete()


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
    ) -> None:
        self.view_path = view_path
        self.socket_tool = "%s_socket" % name
        self.title = title
        self.url = url
        self.host = host
        self.stylesheets = stylesheets
        self.get_user = get_user
        self.poll_ms = int(poll_interval * 1000) if poll_interval else None
        self.max_connections = max_connections
        self.parameters = self._mount_parameters(view_class)
        self._arguments = self._arguments_model()
        self._connections: Dict[str, _Connection] = {}
        self._opening = 0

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
        params = self.mount_params(arguments)
        user = await self._user(context)
        self._expire()
        if len(self._connections) + self._opening >= self.max_connections:
            raise _Refused("too many open views; close one and try again")
        self._opening += 1
        try:
            session, principal = await sync_to_async(_open_session)(user)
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
            connection = _Connection(scope, user.pk, params)
            try:
                await connection.open()
            except BaseException:
                self._disconnect(connection)
                raise
        finally:
            self._opening -= 1
        return connection

    def _disconnect(self, connection: _Connection) -> "asyncio.Task[None]":
        """Close ``connection`` and delete the session made for it.

        A task of its own, so a cancelled tool call does not cut it short.
        """

        async def disconnect() -> None:
            connection.close()
            await connection.finished()
            await sync_to_async(_delete_session)(connection.scope["session"])

        task = asyncio.get_running_loop().create_task(disconnect())
        _closing.add(task)
        task.add_done_callback(_closed)
        return task

    def _drop(self, key: str) -> None:
        connection = self._connections.pop(key, None)
        if connection is not None:
            self._disconnect(connection)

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

    # -- the tools -----------------------------------------------------------

    def _frame(self, raw: str, connection: _Connection) -> Optional[Dict[str, Any]]:
        """A client frame, held to this app's view and arguments; ``None`` for
        one an MCP App does not carry."""
        frame = json.loads(raw)
        if not isinstance(frame, dict):
            raise ValueError("a frame must be an object")
        if frame.get("type") not in _ALLOWED_FRAMES or frame.get("target_id") is not None:
            return None
        if frame["type"] == "mount":
            # The page names neither the view nor its URL, and its arguments
            # are those the connection was opened with, validated as the
            # model's are: it reaches only what the model's tool could show.
            frame.update(self._mount_fields(connection))
        return frame

    def _mount_fields(self, connection: _Connection) -> Dict[str, Any]:
        return {"view": self.view_path, "url": self.url, "params": connection.params}

    async def socket(
        self,
        context: Any,
        connection: str,
        frames: Sequence[str],
        arguments: Mapping[str, Any],
        close: bool,
    ) -> Dict[str, Any]:
        """One bridge call: open, exchange frames, poll or close."""
        if not connection:
            opened = await self.connect(context, arguments)
            connection = secrets.token_urlsafe(24)
            self._connections[connection] = opened
            self._watch(connection)
        current = self._connections.get(connection)
        if current is None or current.owner != (await self._user(context)).pk:
            # Expired, or this process restarted: the client reconnects.
            return {"connection": "", "frames": [], "closed": _ABNORMAL_CLOSE, "poll": None}
        if close:
            self._drop(connection)
            return {"connection": "", "frames": [], "closed": 1000, "poll": None}
        checked = [self._frame(raw, current) for raw in frames]
        await current.exchange([frame for frame in checked if frame is not None])
        # Refused as the consumer refuses a message, not by failing the call:
        # the page would take that for a lost connection and mount again.
        refused = [_REFUSAL for frame in checked if frame is None]
        result = {
            "connection": connection,
            "frames": current.take() + refused,
            "closed": current.closed,
            "poll": _PENDING_POLL_MS if current.busy else self.poll_ms,
        }
        if current.closed is not None:
            self._drop(connection)
        return result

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

        styles = "\n".join(_static_text(name) for name in self.stylesheets)
        return "".join(
            [
                '<!DOCTYPE html>\n<html><head><meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                "<title>%s</title>" % escape(self.title),
                "<style>%s</style>" % _inline_style(styles) if styles else "",
                json_script({"socketTool": self.socket_tool}, "djust-mcp-app"),
                "<script>",
                _inline_script(_static_text("djust/mcp-app-bridge.js")),
                '</script></head><body><div dj-view="%s"></div>' % escape(self.view_path),
                "<script>",
                _inline_script(_static_text("djust/client.min.js")),
                "</script></body></html>",
            ]
        )


#: Disconnects in progress: the event loop keeps only weak references to tasks.
_closing: Set["asyncio.Task[None]"] = set()


def _closed(task: "asyncio.Task[None]") -> None:
    _closing.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("MCP App cleanup failed: %s", type(task.exception()).__name__)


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
) -> None:
    """Publish ``view`` on ``server`` as a tool that shows it in the chat.

    The tool's arguments are the named parameters of the view's ``mount()``
    after ``request``; annotate them, because the annotations become the
    schema the model sees. Each must be a single value (no lists).

    Views are held in this process, like WebSocket views: serve the MCP server
    from one process, or route each client to the same one.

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
            for (``tick``, ``push_to_view``). Off by default. Background work
            started by an event is always collected.
        csp: Origins the page may reach beyond the default of none, as the MCP
            Apps ``csp`` object: ``{"resourceDomains": ["https://cdn..."]}``.
        max_connections: Views open at once; more are refused.
    """
    from django.utils.module_loading import import_string

    from ..live_view import LiveView
    from ..security.mount import resolve_view_class
    from ._sdk import load_sdk

    sdk = load_sdk()
    Context = sdk.Context

    view_class = import_string(view) if isinstance(view, str) else view
    if not (isinstance(view_class, type) and issubclass(view_class, LiveView)):
        raise TypeError("view must be a LiveView class or the dotted path of one")
    app = _App(
        view_class,
        view
        if isinstance(view, str)
        else "%s.%s" % (view_class.__module__, view_class.__qualname__),
        name,
        title or name,
        url=url,
        host=host or _default_host(),
        stylesheets=stylesheets,
        get_user=get_user,
        poll_interval=poll_interval,
        max_connections=max_connections,
    )
    # The mount frame names the view by path, through the same allowlist.
    if resolve_view_class(app.view_path).view_class is not view_class:
        raise ValueError(
            "%s cannot be mounted by its path; define it at module level in an "
            "installed app, or list its module in LIVEVIEW_ALLOWED_MODULES" % app.view_path
        )

    ui_resource: Dict[str, Any] = {"prefersBorder": True}
    if csp:
        ui_resource["csp"] = {key: list(origins) for key, origins in csp.items()}
    uri = "ui://djust/%s" % name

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
    ) -> str:
        try:
            reply = await app.socket(mcp_context, connection, frames, arguments or {}, close)
        except _Refused as exc:
            raise sdk.ToolError(str(exc)) from None
        return json.dumps(reply)

    socket.__annotations__ = {
        "mcp_context": Context,
        "connection": str,
        "frames": List[str],
        "arguments": Optional[Dict[str, Any]],
        "close": bool,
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
    server.resource(
        uri,
        name=name,
        title=title or None,
        description=description,
        mime_type=APP_MIME_TYPE,
        meta={"ui": ui_resource},
    )(app.html)
