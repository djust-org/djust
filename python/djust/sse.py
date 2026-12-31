"""
SSE (Server-Sent Events) transport for djust LiveView.

Provides a fallback transport when WebSocket is unavailable (corporate proxies,
certain enterprise environments). The SSE transport is one-directional:

- Server → Client: EventSource (SSE stream at /djust/sse/<session_id>/)
- Client → Server: HTTP POST to /djust/sse/<session_id>/message/

Feature limitations compared to WebSocket transport:
- No binary file uploads (use WebSocket or direct HTTP upload endpoints)
- No presence tracking (requires persistent bidirectional channel)
- No embedded child-view scoped updates (full-page updates only)

What an SSE session gets from the server, as a WebSocket does: ``tick_every`` /
``handle_tick()``, ``await self.server_push(handler, payload)`` from the view's own
code (#3809), and ``push_to_view()`` groups, ``scope=`` push scopes and ``db_notify``
(#3885): each SSE view takes a channel on the channel layer and joins the same
groups (``djust._internal.transport.sse_channels``), so a push from another process reaches it with a
shared layer.

Usage: Add SSE URL patterns to your Django URL configuration::

    from djust.sse import sse_urlpatterns
    from django.urls import path, include

    urlpatterns = [
        ...
        path("djust/", include(sse_urlpatterns)),
    ]

Or register the views directly::

    from djust.sse import DjustSSEStreamView, DjustSSEMessageView

    urlpatterns = [
        path("djust/sse/<str:session_id>/", DjustSSEStreamView.as_view()),
        path("djust/sse/<str:session_id>/message/", DjustSSEMessageView.as_view()),
    ]

Transport negotiation is handled automatically in the djust client JS:
the client tries WebSocket first, then falls back to SSE if the WebSocket
connection fails after the maximum number of reconnect attempts.

Multi-process note: SSE sessions are stored in-process. In multi-process
deployments the SSE stream GET and event POST requests must be routed to the
same worker process (e.g., nginx ``ip_hash`` or a sticky load-balancer).
"""

import asyncio
import contextlib
import inspect
import json
import logging
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, Optional, cast

from asgiref.sync import sync_to_async
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
    StreamingHttpResponse,
)
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from djust._internal.transport.protocol import (
    PROTOCOL_FIELD,
    PROTOCOL_HEADER,
    PROTOCOL_QUERY_PARAM,
    PROTOCOL_VERSION,
    anote_refusal,
    client_protocol_ok,
    mismatch_response,
    reload_frame,
    request_protocol_ok,
    session_key_of,
)
from .rate_limit import ConnectionRateLimiter
from .security import sanitize_for_log
from .serialization import DjangoJSONEncoder

logger = logging.getLogger(__name__)

# In-memory SSE session registry: session_id → SSESession.
# Sessions are created by DjustSSEStreamView.get() and removed when the stream closes.
_sse_sessions: Dict[str, "SSESession"] = {}

# SSE keepalive interval in seconds (sent as ":" comment lines)
_KEEPALIVE_TIMEOUT = 25.0

# How long a registered session may wait for Django to start streaming its
# response before it is dropped as abandoned (#3164). Django starts iterating
# right after the view returns, so this only fires when the client went away
# first and the handler was cancelled before it could close the response.
_STREAM_START_DEADLINE_S = 30.0

# How long to retain a session after the stream closes, in seconds.
# Allows in-flight event POSTs to still find the session briefly.
_SESSION_LINGER_S = 5.0

#: How long a closed stream waits for an event POST still being dispatched on
#: its session before disposing it anyway (#3221 review I3): the explicit
#: save cap.
_CLOSE_DISPATCH_WAIT_S = 10.0

# ---- Resource-exhaustion caps (Finding #25, CWE-770/CWE-400) ----------------
# The WebSocket transport throttles abusive clients via ConnectionRateLimiter;
# the SSE stream-GET path had no equivalent ceiling, so a scripted client could
# allocate unbounded long-lived sessions (each a registered SSESession + queue +
# mounted view). These caps bound that growth. Both are module constants with
# sensible defaults, overridable per-project via settings.
#
# Per-client cap is keyed by owner principal (authenticated user pk, else the
# anonymous Django session key — see Finding #24), falling back to client IP.
# Exceeding it returns HTTP 429. The global cap on len(_sse_sessions) returns
# HTTP 503 when the whole process is saturated.
_MAX_SESSIONS_PER_CLIENT = 20
_MAX_SESSIONS_TOTAL = 10_000

#: Back-pressure for server-driven frames (#3809). ``SSESession.push`` is a
#: ``put_nowait`` on an unbounded queue, so a producer never waits for a client
#: that stopped reading. At this many queued frames a tick is skipped and a
#: ``self.server_push()`` is deferred (queued, coalescing, bounded) until the
#: client drains below it. Frames answering an event are never held back.
_MAX_QUEUED_SERVER_FRAMES = 128


def _max_sessions_per_client() -> int:
    """Per-client live-session cap (settings-overridable)."""
    from django.conf import settings

    return int(getattr(settings, "DJUST_SSE_MAX_SESSIONS_PER_CLIENT", _MAX_SESSIONS_PER_CLIENT))


def _max_sessions_total() -> int:
    """Global live-session cap (settings-overridable)."""
    from django.conf import settings

    return int(getattr(settings, "DJUST_SSE_MAX_SESSIONS_TOTAL", _MAX_SESSIONS_TOTAL))


# ---- Registry lock + cap reservations (#3164) --------------------------------
# The caps used to count, await the mount, then register, so concurrent GETs
# all passed the count and overshot the cap; with several event loops
# (``djust serve --loops N``) those GETs are truly parallel. A GET now reserves
# its slot under this lock BEFORE the mount and converts the reservation into a
# registration (or releases it) under the same lock, so the count every GET
# checks includes the mounts still in flight. The lock also makes the
# registry's check-and-set / check-and-pop steps atomic across loops.
_sse_registry_lock = threading.Lock()
#: Stream GETs still mounting, per session id (#3254). Only read for a presence
#: backend on the old one-record-per-user contract: a reconnect's mount joins
#: presence BEFORE the new session is registered, so the old session's close
#: must treat an id with a mount in flight as already replaced.
_sse_mounting: Dict[str, int] = {}
#: In-flight reservations per cap key (see ``_client_cap_key``).
_sse_reserved: Dict[str, int] = {}
#: Sum of ``_sse_reserved``.
_sse_reserved_total = 0


def _owner_key(user_pk: Any, session_key: Optional[str]) -> tuple:
    """The principal an SSE session is bound to (Finding #24), as one value.

    The single builder for the owner tuple: the stream GET and the registry's
    conflict checks both go through it, so they cannot drift (#3164).
    """
    if user_pk is not None:
        return ("user", user_pk)
    return ("session", session_key)


def _owner_identity(session: "SSESession") -> tuple:
    """The principal ``session`` is bound to."""
    return _owner_key(session._owner_user_pk, session._owner_session_key)


def _blocks_id_reuse(existing: Optional["SSESession"], owner: tuple) -> bool:
    """Whether ``existing`` keeps another owner from taking its id (#3164).

    Only a LIVE session does. One whose stream has closed or is closing (in
    its linger window, or shut down) is replaceable: that is a tab whose owner
    changed (a login or logout elsewhere rotated the session) reconnecting
    with the id it already had.
    """
    if existing is None or _owner_identity(existing) == owner:
        return False
    return existing.active and not existing._stream_closed


def _sse_load() -> int:
    """Registered sessions plus in-flight reservations (what the global cap counts)."""
    with _sse_registry_lock:
        return len(_sse_sessions) + _sse_reserved_total


def _reserve_sse_slot(cap_key: str, session_id: str, owner: tuple) -> Optional[str]:
    """Reserve one session slot for ``cap_key``, or say why not.

    Returns ``None`` on success (the caller MUST later call
    :func:`_register_sse_session` or :func:`_release_sse_slot`), else
    ``"conflict"`` (``session_id`` is live under another owner), ``"total"``
    (global cap) or ``"client"`` (per-client cap).
    """
    global _sse_reserved_total
    max_total = _max_sessions_total()
    max_client = _max_sessions_per_client()
    with _sse_registry_lock:
        if _blocks_id_reuse(_sse_sessions.get(session_id), owner):
            return "conflict"
        if len(_sse_sessions) + _sse_reserved_total >= max_total:
            return "total"
        held = _count_sessions_for_client(cap_key) + _sse_reserved.get(cap_key, 0)
        if held >= max_client:
            return "client"
        _sse_reserved[cap_key] = _sse_reserved.get(cap_key, 0) + 1
        _sse_reserved_total += 1
        return None


def _release_reservation_locked(cap_key: str) -> None:
    global _sse_reserved_total
    held = _sse_reserved.get(cap_key, 0)
    if held <= 0 or _sse_reserved_total <= 0:
        # A second release of one reservation. Refuse it loudly rather than
        # clamp: a silent clamp would hide the bug and could free a slot that
        # another GET still holds.
        logger.error(
            "SSE: reservation for %s released twice (held=%d, total=%d); ignoring",
            sanitize_for_log(cap_key),
            held,
            _sse_reserved_total,
        )
        return
    if held > 1:
        _sse_reserved[cap_key] = held - 1
    else:
        del _sse_reserved[cap_key]
    _sse_reserved_total -= 1


def _release_sse_slot(cap_key: str) -> None:
    """Give back a reservation whose mount did not register a session."""
    with _sse_registry_lock:
        _release_reservation_locked(cap_key)


def _begin_sse_mount(session_id: str) -> None:
    with _sse_registry_lock:
        _sse_mounting[session_id] = _sse_mounting.get(session_id, 0) + 1


def _end_sse_mount(session_id: str) -> None:
    with _sse_registry_lock:
        left = _sse_mounting.get(session_id, 0) - 1
        if left > 0:
            _sse_mounting[session_id] = left
        else:
            _sse_mounting.pop(session_id, None)


def _sse_session_superseded(session: "SSESession") -> bool:
    """Whether a reconnect has replaced ``session`` under its id, or is mounting to (#3254)."""
    with _sse_registry_lock:
        current = _sse_sessions.get(session.session_id)
        if current is not None and current is not session:
            return True
        return _sse_mounting.get(session.session_id, 0) > 0


def _register_sse_session(cap_key: str, session_id: str, session: "SSESession") -> bool:
    """Turn ``cap_key``'s reservation into the registration of ``session``.

    Refuses (returns ``False``, reservation released) when another owner
    registered ``session_id`` while this GET was mounting. The same owner
    re-using its id (EventSource auto-reconnect) replaces its old session.
    """
    with _sse_registry_lock:
        _release_reservation_locked(cap_key)
        if _blocks_id_reuse(_sse_sessions.get(session_id), _owner_identity(session)):
            return False
        _sse_sessions[session_id] = session
        return True


def _unregister_sse_session(session_id: str, session: "SSESession") -> None:
    """Drop ``session`` from the registry only if it is still the one there."""
    with _sse_registry_lock:
        if _sse_sessions.get(session_id) is session:
            del _sse_sessions[session_id]


def _carry_save_ordering(old_runtime: Any, new_runtime: Any) -> None:
    """Order a new runtime's saves after an old runtime's still-running one.

    Saves are ordered per runtime (``_run_explicit_save``). On SSE a
    navigation and a reconnect each create a new runtime for the same browser
    session, and a save writes the whole session, so an old save landing late
    could overwrite what the new page wrote (#3212 review N3). The single
    save thread used to order them by accident; with a pool, the new runtime
    starts out waiting for the old one's save instead.
    """
    pending = getattr(old_runtime, "_explicit_save_pending", None)
    if pending is None or pending.done():
        return
    if getattr(new_runtime, "_explicit_save_pending", None) is None:
        new_runtime._explicit_save_pending = pending


async def _flush_session_states(session: "SSESession", reason: str) -> None:
    """Write what the session's views' deferred turns left unsaved (design:
    save frequency): the page view's and each view beside it. Never raises."""
    runtimes = [session.runtime, *(slot.runtime for slot in list(session._slots.values()))]
    for runtime in runtimes:
        flush = getattr(runtime, "flush_state", None)
        if flush is None:
            continue
        try:
            await flush(reason=reason)
        except Exception:  # noqa: BLE001 — teardown goes ahead whatever storage does
            logger.warning("SSE: view state flush at %s failed", reason)


async def _linger() -> None:
    """The closed stream's grace period for in-flight event POSTs."""
    await asyncio.sleep(_SESSION_LINGER_S)


async def _shutdown_closed_session(session: "SSESession") -> None:
    """Dispose a closed stream's own session, as a WebSocket disconnect does (#3221).

    Cancels its waiters (and an explicit view's background work), removes upload temp files
    and runs unregister hooks. Runs after the linger and after an event POST
    still being dispatched has finished (waited for up to
    ``_CLOSE_DISPATCH_WAIT_S``), so no turn is torn down mid-way. Explicit and
    legacy views are both disposed (``SSESession.shutdown``, #3232). The app
    hooks run after the linger, so after a reconnect's mount (unlike a
    WebSocket disconnect).

    Always this stream's OWN session. When a same-owner reconnect has already
    replaced it under the id, the reconnect mounted a new session with its own
    view; nothing routes to the old one any more, so it is disposed too, and
    the replacement is untouched.
    """
    # Every view's running turn is waited for (#3252): the page view's, and the
    # views beside it. Each wait is bounded on its own.
    held: list[asyncio.Lock] = []
    try:
        slot_locks = [slot.dispatch_lock for slot in list(session._slots.values())]
        for lock in [session._dispatch_lock, *slot_locks]:
            try:
                # Bounded (review I3): a turn stuck in storage must not keep the
                # closed session, its runtime and view alive indefinitely. By the
                # cap the turn has finished or is wedged, and a closed stream has
                # nobody to send its frame to.
                await asyncio.wait_for(lock.acquire(), timeout=_CLOSE_DISPATCH_WAIT_S)
                held.append(lock)
            except asyncio.TimeoutError:
                logger.warning(
                    "SSE: closed session %s still dispatching after %ss; disposing it anyway",
                    sanitize_for_log(session.session_id),
                    _CLOSE_DISPATCH_WAIT_S,
                )
        # A POST that arrived during the linger may have changed state again.
        await _flush_session_states(session, "disconnect")
        session.shutdown()
    except Exception:  # noqa: BLE001 — view hooks are app code; values stay out of logs
        logger.warning(
            "SSE: shutting down closed session %s failed", sanitize_for_log(session.session_id)
        )
    finally:
        for lock in held:
            lock.release()


class _StreamGuard:
    """Unregisters a mounted SSE session whose stream never started (#3164).

    A registered session is normally removed by its stream generator's
    ``finally``. If the client disconnects before Django starts iterating the
    response, the generator never runs, so that ``finally`` never runs either
    and the session would count against the caps forever. Two exits cover it,
    and both drop the session only if the stream had not started (a started
    stream cleans up after itself):

    * Django calls the response's ``close()`` once it is done with it.
    * When the ASGI handler is cancelled before it can close the response, a
      start deadline (``_STREAM_START_DEADLINE_S``, scheduled on the loop by
      the GET) abandons a stream that never began. Not a GC finalizer: the
      response (or a middleware's replacement of it) may be dropped while the
      stream is still being served.

    The deadline timer is cancelled as soon as the stream starts or is
    abandoned, so it never keeps a closed session (and its view) in memory.
    An abandoned session is also shut down, so a view it mounted is disposed
    of instead of waiting for garbage collection.
    """

    def __init__(self, session_id: str, session: Optional["SSESession"]) -> None:
        self._session_id = session_id
        self._session = session
        self._lock = threading.Lock()
        self._started = False
        self._abandoned = False
        self._deadline: Optional[asyncio.TimerHandle] = None
        self._deadline_task: Optional["asyncio.Future[None]"] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def arm_deadline(self, delay: float) -> None:
        """Schedule the abandon check on the running loop after ``delay`` seconds."""
        self._loop = asyncio.get_running_loop()
        self._deadline = self._loop.call_later(delay, self.deadline_expired)

    def _cancel_deadline(self) -> None:
        handle, loop = self._deadline, self._loop
        self._deadline = None
        if handle is None or loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            handle.cancel()
        elif not loop.is_closed():
            # response.close() runs in a worker thread (sync_to_async).
            loop.call_soon_threadsafe(handle.cancel)

    def deadline_expired(self) -> None:
        # On the loop thread: shutting the view down may do sync work, so do
        # it in a worker thread like the other SSE teardown paths.
        self._deadline = None
        # Keep a reference: the loop holds tasks only weakly.
        self._deadline_task = asyncio.ensure_future(sync_to_async(self.abandon)())

    def start(self) -> bool:
        """Mark the stream started; ``False`` if it was already abandoned."""
        with self._lock:
            if self._abandoned:
                return False
            self._started = True
        self._cancel_deadline()
        return True

    def abandon(self) -> None:
        """Drop the session now if its stream never started. Idempotent."""
        with self._lock:
            if self._started or self._abandoned:
                return
            self._abandoned = True
            session = self._session
        self._cancel_deadline()
        if session is not None:
            session._stream_closed = True
            _unregister_sse_session(self._session_id, session)
            session.shutdown()


class _SSEStream:
    """The SSE response body: the stream generator plus its ``_StreamGuard``.

    ``StreamingHttpResponse`` iterates ``__aiter__`` and, because this object
    has ``close()``, calls it from ``response.close()``.
    """

    def __init__(self, agen: AsyncIterator[str], guard: _StreamGuard) -> None:
        self._agen = agen
        self._guard = guard

    def __aiter__(self) -> AsyncIterator[str]:
        return self._agen

    def close(self) -> None:
        self._guard.abandon()


def _originating(runtime: Any) -> Any:
    """Tag the pushes a POSTed turn's handlers send with the view's channel (#1677).

    ``push_to_view`` stamps the tag on the message, and the view's own channel
    member skips a push that carries it: the session's event answer already
    carried that state. The SSE twin of the WebSocket event turn's tag (#3885).
    """
    from .push import originating_turn

    return originating_turn(getattr(runtime.transport, "origin_token", None))


class SSESession:
    """
    Per-connection state for a single SSE client.

    Holds the mounted LiveView instance and an asyncio Queue used to pass
    server-side update messages to the SSE stream generator.

    Also exposes the minimal interface required by ``_validate_event_security``
    (``send_error``, ``close``, ``_client_ip``) so that security utilities from
    ``websocket_utils`` can be reused without modification.
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.view_instance: Optional[Any] = None
        from djust._internal.transport.outbound_buffer import (
            ByteCountingQueue,
            outbound_buffer_limit,
        )

        self.queue: ByteCountingQueue = ByteCountingQueue()
        #: Bytes of frames that may wait for a slow reader before the stream is
        #: ended so the client reconnects and resyncs (#3658). 0 = no limit.
        self._outbound_limit = outbound_buffer_limit()
        #: Set when the limit ended the stream: frames after it are dropped.
        self._outbound_overflowed = False
        # Set once shutdown() queued the close sentinel: the stream reads
        # nothing after it, so later pushes are dropped (#3232).
        self._closed_sentinel_queued = False
        # The digest of the parameter-contract manifest last queued in full; a
        # reconnect is a new session, so it starts again with a full one (#4307).
        self._parameter_contract_sent: Optional[str] = None
        # The closing stream waits ``_SESSION_LINGER_S`` for event POSTs still
        # in flight; a client that knows it has none (djust.testing's LiveSSE,
        # whose every POST was answered) skips the wait for this session only.
        self._skip_close_linger = False
        # True while a live_redirect_mount mounts its destination (#3036).
        self._replacing_view = False
        # True when this session's stream GET re-opened a known id (an
        # EventSource reconnect): its mount runs as a ``reconnect`` turn.
        self._mount_reconnect = False
        # Presence untracks scheduled by shutdown() (#3254): held so a task is
        # not garbage-collected before it finishes, dropped when it does.
        self._presence_untrack_tasks: set[asyncio.Task] = set()
        # Views whose presence the stream's close already untracked (before its
        # flush, #4164): ``shutdown`` does not untrack them again.
        self._presence_untracked: set[int] = set()
        # In-flight ``disconnected()`` hook runs (#3007), held until they finish.
        self._disconnected_tasks: set[asyncio.Task] = set()
        # The views mounted beside the page view (#3252), by ``target_id``. Empty
        # for a page with no lazy views, which behaves exactly as before.
        self._slots: dict[str, Any] = {}
        # The loop that serves the stream GET. With several event loops
        # (djust serve --loops N, #3128) a later event POST can arrive on
        # another loop; it hops here, because the queue, the locks and the
        # view's background tasks belong to this loop.
        try:
            self._loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self.active = True
        # #3164: set when this session's stream closes (before its linger), so
        # another owner may take the id; ``active`` stays True through the
        # linger so in-flight POSTs still dispatch.
        self._stream_closed = False
        # Built from ``DJUST_CONFIG["rate_limit"]`` like the WebSocket's,
        # now that every POSTed frame is charged to it (ADR-044 D7).
        from .config import config as _djust_config

        _rl = _djust_config.get("rate_limit", {})
        _rl = _rl if isinstance(_rl, dict) else {}
        self._rate_limiter: ConnectionRateLimiter = ConnectionRateLimiter(
            rate=_rl.get("rate", 100),
            burst=_rl.get("burst", 20),
            max_warnings=_rl.get("max_warnings", 3),
            upload_rate=_rl.get("upload_rate", 200),
            upload_burst=_rl.get("upload_burst", 400),
        )
        self._client_ip: Optional[str] = None
        # Serialize POST turns separately from render/result application.
        #: The page view's: one of its turns at a time. Each view mounted
        #: beside it has its own (``SSESlot.dispatch_lock``), so a slow turn in
        #: one view does not delay the others (#3252).
        self._dispatch_lock = asyncio.Lock()
        self._render_lock = asyncio.Lock()
        #: Orders the changes of which views the session hosts (a mount, a
        #: replacement, a navigation). Taken before any view's lock.
        self._structure_lock = asyncio.Lock()

        # ---- Owner binding (Finding #24, CWE-639/CWE-862) -------------------
        # The client-chosen session_id alone is NOT an authorization capability:
        # whoever learns it could otherwise drive this view with the MOUNTER's
        # captured request.user. We bind the session to its creating principal
        # at stream-GET creation and re-verify on every event/message POST.
        #
        #   * authenticated mounter -> bound by user pk (_owner_user_pk)
        #   * anonymous mounter      -> bound by Django session key
        #     (_owner_session_key; forced non-None at GET so anonymous sessions
        #     are tied to the browser session cookie)
        self._owner_user_pk: Optional[Any] = None
        self._owner_session_key: Optional[str] = None

        # The live event-POST request, stamped by the /message/ endpoint
        # just before dispatch so the event's authorization
        # (SSESessionTransport.explicit_event_request, ADR-038) validates against
        # the CURRENT POSTer's request.user — not the stale mount request. None
        # until the first event POST, and consumed by each event.
        self._event_request: Optional[Any] = None

        # The mount-time request (the original stream-GET's request), stamped by
        # DjustSSEStreamView.get just before dispatch_mount. Read by
        # SSESessionTransport.build_request (runtime.py:1515) so the runtime mount
        # path sees the authenticated user/session/path. None until the stream-GET
        # stamps it.
        self._request: Optional[Any] = None

        # Lazy: avoid circular import at module load. The runtime is the
        # transport-agnostic dispatcher (#1237) and is shared with the WS
        # consumer's ``handle_url_change`` shim.
        from .runtime import SSESessionTransport, ViewRuntime

        self.runtime = ViewRuntime(SSESessionTransport(self), rate_limiter=self._rate_limiter)

    # ------------------------------------------------------------------ #
    # Queue helpers
    # ------------------------------------------------------------------ #

    async def dispatch(self, request: HttpRequest, data: dict[str, Any]) -> None:
        """Dispatch an owner-checked POST without sharing its request mid-turn.

        A POST takes the lock of the view it is for, so turns of different views
        run at the same time and a view's own turns run one at a time. A
        navigation replaces every view, so it takes them all.

        Every POSTed frame is charged to the session's per-connection rate
        limiter first, as the WebSocket charges every frame on arrival (ADR-044
        D7: rate limiting stays at transport ingress). Root-view events,
        ``url_change`` and page mounts were not charged over SSE before.
        """
        frame_type = data.get("type")
        if not self._rate_limiter.check(frame_type if isinstance(frame_type, str) else "unknown"):
            await self.send_error(
                "Rate limit exceeded", code="rate_limited", **self._ref_fields(data)
            )
            if self._rate_limiter.should_disconnect():
                self.shutdown()
            return
        if data.get("target_id") is not None:
            # A view mounted beside the page view (#3252) has its own runtime; a
            # frame that names none that is mounted is refused, never answered by
            # the page view (which would run the event on the wrong view).
            await self._dispatch_slot_frame(request, data)
            return
        if data.get("type") == "live_redirect_mount":
            await self._navigate(request, data)
            return
        async with self._dispatch_lock:
            if not self.active:
                await self.send_error("SSE session closed. Please reload the page.")
                return
            self._event_request = request
            try:
                with _originating(self.runtime):
                    await self.runtime.dispatch_message(data)
            finally:
                self._event_request = None

    async def _navigate(self, request: HttpRequest, data: dict[str, Any]) -> None:
        """A ``live_redirect_mount``: wait for every view's running turn, then replace the page.

        Charged to the rate limiter by :meth:`dispatch`, like every frame.
        """
        # Lock order: structure, the page view, then each view beside it in the
        # order it mounted. Nothing takes them in another order.
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(self._structure_lock)
            await stack.enter_async_context(self._dispatch_lock)
            for slot in list(self._slots.values()):
                await stack.enter_async_context(slot.dispatch_lock)
            if not self.active:
                await self.send_error("SSE session closed. Please reload the page.")
                return
            self._event_request = request
            try:
                await self._replace_view(request, data)
            finally:
                self._event_request = None

    # ------------------------------------------------------------------ #
    # Views mounted beside the page view (#3252)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _ref_fields(data: dict[str, Any]) -> Dict[str, Any]:
        """The ``ref`` of an event frame, echoed on its refusal so the client settles it."""
        ref = data.get("ref")
        if type(ref) is int or type(ref) is float:
            try:
                return {"ref": int(ref)}
            except (ValueError, OverflowError):
                # A forged NaN/infinity ref is not echoed.
                pass
        return {}

    async def sleep_idle_views(self) -> None:
        """Pack the pages nothing has rendered for a while (:mod:`djust._internal.transport.idle_sleep`)."""
        from djust._internal.transport.idle_sleep import sleep_if_idle

        await sleep_if_idle(self.view_instance, self._render_lock)
        for slot in list(self._slots.values()):
            await sleep_if_idle(slot.view, slot.session._render_lock)

    @staticmethod
    def _max_slots() -> int:
        from djust._internal.transport.view_slots import DEFAULT_MAX_SLOTS
        from .config import config as djust_config

        limit = djust_config.get("max_views_per_connection", DEFAULT_MAX_SLOTS)
        return limit if type(limit) is int and limit > 0 else DEFAULT_MAX_SLOTS

    async def _dispatch_slot_frame(self, request: HttpRequest, data: dict[str, Any]) -> None:
        """Route a frame that names a ``target_id`` to the view mounted there."""
        from djust._internal.transport.sse_slots import valid_target_id

        target_id = data.get("target_id")
        fields = {"code": "view_unavailable", **self._ref_fields(data)}
        if not valid_target_id(target_id):
            await self.send_error("Invalid view address", **fields)
            return
        frame_type = data.get("type")
        # Every frame (mount and unmount included) was charged by dispatch().
        if frame_type == "mount":
            await self._mount_slot(request, data)
            return
        slot = self._slots.get(target_id)
        if frame_type == "unmount":
            if slot is not None:
                # What its deferred turns left unsaved first (the flush takes
                # the render lock itself; design: save frequency).
                flush = getattr(slot.runtime, "flush_state", None)
                if flush is not None:
                    await flush(reason="navigation")
                # After the turns of that view that are running or queued.
                async with slot.dispatch_lock, slot.session._render_lock:
                    if self._slots.get(target_id) is slot:
                        await self._release_slot(target_id, reason="view_unmounted")
            return
        if slot is None or slot.view is None:
            # Unmounted, forged or never mounted: answering with the page view
            # would run the event on the wrong view.
            await self.send_error("No view is mounted at this address", **fields)
            return
        async with slot.dispatch_lock:
            if self._slots.get(target_id) is not slot or slot.view is None:
                # Its view went while this turn waited for its lock.
                await self.send_error("No view is mounted at this address", **fields)
                return
            if not self.active:
                await self.send_error("SSE session closed. Please reload the page.")
                return
            slot.session._event_request = request
            try:
                with _originating(slot.runtime):
                    await slot.runtime.dispatch_message(data)
            finally:
                slot.session._event_request = None

    async def _mount_slot(self, request: HttpRequest, data: dict[str, Any]) -> None:
        """Mount the view of a ``mount`` frame that names a ``target_id``.

        The view is added beside the page view and the other slots, none of
        which is touched; a view already mounted at that address is replaced
        (the same container hydrating again). Its ``mount`` reply, and every
        later frame of the view, carry the ``target_id``.
        """
        from djust._internal.transport.sse_navigation import page_request
        from djust._internal.transport.sse_slots import SSESlot
        from .security.mount import validate_mount_url

        target_id = data["target_id"]
        fields = {"code": "view_unavailable"}
        if self.view_instance is None:
            await self.send_error("The page view is not mounted yet", **fields)
            return
        url, params = data.get("url", "/"), data.get("params") or {}
        if not isinstance(url, str) or not url or validate_mount_url(url) != url:
            await self.send_error("Invalid mount URL", **fields)
            return
        if not isinstance(params, dict):
            await self.send_error("Invalid mount parameters", **fields)
            return
        async with self._structure_lock:
            if not self.active:
                await self.send_error("SSE session closed. Please reload the page.")
                return
            previous = self._slots.get(target_id)
            if previous is not None:
                # The same container hydrating again: that view goes, after the
                # turns of it that are running.
                async with previous.dispatch_lock, previous.session._render_lock:
                    if self._slots.get(target_id) is previous:
                        await self._release_slot(target_id, reason="view_replaced")
            elif len(self._slots) >= self._max_slots():
                logger.warning(
                    "SSE: refused a mount: this session already hosts %d views", len(self._slots)
                )
                await self.send_error("Too many views on this connection", **fields)
                return
            target_request = await sync_to_async(page_request)(request, url, params)
            slot = SSESlot(self, target_id)
            slot.session._request = target_request
            self._slots[target_id] = slot
            # Nothing else holds the new view's locks: its events find the slot
            # but no view until the mount has finished, and are refused (before
            # per-view locks they waited behind the mount on the one session
            # lock; the stock client sends none until it has the mount reply).
            async with slot.dispatch_lock, slot.session._render_lock:
                slot.session._event_request = request
                try:
                    await slot.runtime.dispatch_message(
                        {
                            **data,
                            "type": "mount",
                            "url": target_request.path_info,
                            "params": params,
                        }
                    )
                except BaseException:
                    await self._release_slot(target_id, reason="mount_failed")
                    raise
                finally:
                    slot.session._event_request = None
                if slot.runtime.view_instance is None or not slot.session.mount_sent:
                    # Refused (the verdict frame was sent) or failed: no view stays.
                    await self._release_slot(target_id, reason="mount_failed")

    async def _release_slot(self, target_id: str, *, reason: str) -> None:
        """Tear down the view at ``target_id``; the page view and the others stay live."""
        slot = self._slots.pop(target_id, None)
        if slot is None:
            return
        view = slot.view
        slot.runtime.stop_server_work()
        slot.runtime.view_instance = None
        slot.session.view_instance = None
        if view is None:
            return
        await self._untrack_replaced_presence(view)
        try:
            from djust._internal.transport.child_lifecycle import (
                fire_view_disconnected,
                release_root_view,
            )

            try:
                await fire_view_disconnected(view)
            finally:
                await sync_to_async(release_root_view)(view, navigation=False, reason=reason)
        except Exception:  # noqa: BLE001 — teardown must go on
            logger.warning("SSE: releasing a view mounted beside the page view failed")

    async def _release_all_slots(self, *, reason: str) -> None:
        for target_id, slot in list(self._slots.items()):
            # Under the view's own render lock, so a background result of it
            # cannot render into the view being released (#3252).
            async with slot.session._render_lock:
                await self._release_slot(target_id, reason=reason)

    async def _replace_view(self, request: HttpRequest, data: dict[str, Any]) -> None:
        """Replace the page via shared mount/auth, using this POST's identity.

        Unlike WebSocket, SSE does not preserve sticky children. A new runtime
        detaches all old background work from the new page.
        """
        from . import LiveView
        from djust._internal.transport.sse_navigation import page_request
        from .runtime import SSESessionTransport, ViewRuntime
        from .security.mount import validate_mount_url

        url, params = data.get("url"), data.get("params", {})
        if not isinstance(url, str) or not url or validate_mount_url(url) != url:
            await self.send_error("Invalid navigation URL")
            return
        if not isinstance(params, dict):
            await self.send_error("Invalid navigation parameters")
            return
        target_request = await sync_to_async(page_request)(request, url, params)
        match = target_request.resolver_match
        view_class = getattr(match.func, "view_class", None) if match is not None else None
        if not isinstance(view_class, type) or not issubclass(view_class, LiveView):
            await self.send_error("Navigation target is not a LiveView")
            return

        from djust._internal.exposure.diagnostics import (
            diagnostic_scope,
            restrict_diagnostics,
            watch_diagnostic_owner,
        )

        # ADR-038 D-a: the replaced page and the target class (there is no
        # target instance yet) each restrict. A failure escaping this scope
        # for a nonlegacy owner stays restricted in the POST's scope, which
        # answers with a value-free 500.
        # What the outgoing views' deferred turns left unsaved is written
        # before they go (Back mounts the page again from the store), and
        # before the render lock, which the flush takes itself.
        await _flush_session_states(self, "navigation")
        with diagnostic_scope():
            restrict_diagnostics(view_class)
            restrict_diagnostics(self.view_instance)
            watch_diagnostic_owner(self, "view_instance")
            async with self._render_lock:
                # A navigation replaces every view of the session: the ones
                # mounted beside the page view go with it (#3252); the
                # destination's own lazy containers hydrate again.
                await self._release_all_slots(reason="view_navigation")
                old_runtime, old_view = self.runtime, self.view_instance
                old_runtime.stop_server_work()
                old_runtime.view_instance = None
                self.view_instance = None
                # With one record per user (a backend on the old contract) the
                # old page's presence goes BEFORE the new page mounts, as it
                # always did: the new page's join and this leave would address
                # the same record. A per-connection backend waits (#3254).
                untrack_after_mount = False
                if old_view is not None and getattr(old_view, "_presence_tracked", False):
                    from .presence import PresenceManager

                    if await sync_to_async(PresenceManager.per_connection)():
                        untrack_after_mount = True
                    else:
                        await self._untrack_replaced_presence(old_view)
                if old_view is not None:
                    try:
                        from djust._internal.transport.child_lifecycle import (
                            fire_view_disconnected,
                            release_root_view,
                        )

                        # The teardown the WebSocket live_redirect shares
                        # (#3244); SSE keeps no sticky children, so every
                        # child goes with the page. Its presence is untracked
                        # below, after the new page has mounted (#3254). The old
                        # page's ``disconnected()`` hook (#3007) runs first, as
                        # on a ``live_redirect``; the release follows it even if
                        # the hook is cancelled.
                        try:
                            await fire_view_disconnected(old_view)
                        finally:
                            await sync_to_async(release_root_view)(
                                old_view, navigation=True, reason="view_navigation"
                            )
                    except Exception:
                        logger.warning("SSE old view cleanup failed during navigation")
                try:
                    self._request = target_request
                    self.runtime = ViewRuntime(
                        SSESessionTransport(self), rate_limiter=self._rate_limiter
                    )
                    # The old page's save may still be running (#3212): the new
                    # page's saves wait for it, so it cannot land over them.
                    _carry_save_ordering(old_runtime, self.runtime)
                    watch_diagnostic_owner(self.runtime, "view_instance")
                    # #3036: the mount frame carries the destination's page shell.
                    self._replacing_view = True
                    try:
                        await self.runtime.dispatch_mount(
                            {
                                **data,
                                "type": "mount",
                                "view": f"{view_class.__module__}.{view_class.__qualname__}",
                                "url": target_request.path_info,
                                "has_prerendered": False,
                            }
                        )
                    finally:
                        self._replacing_view = False
                    if self.runtime.view_instance is None:
                        self.view_instance = None
                        self.shutdown()
                    else:
                        await self.runtime._flush_all_pending("mount")
                finally:
                    if untrack_after_mount:
                        # Same-room navigation: the new page joined the room as
                        # a second connection of the user, so the user is never
                        # absent and nothing leaves or rejoins (#3254).
                        await self._untrack_replaced_presence(old_view)

    async def _untrack_replaced_presence(self, old_view: Any) -> None:
        """Untrack the presence of the page a navigation replaced (#3254); never raises."""
        from djust._internal.transport.child_lifecycle import untrack_view_presence

        if not getattr(old_view, "_presence_tracked", False):
            return
        try:
            await sync_to_async(untrack_view_presence)(old_view)
        except Exception:  # noqa: BLE001 — presence cleanup is best effort
            logger.warning("SSE old view presence cleanup failed during navigation")

    def push(self, msg: Dict[str, Any]) -> None:
        """Enqueue a message to be sent to the SSE client.

        Dropped once ``shutdown()`` has queued the close sentinel: the stream
        stops at the sentinel, so a later frame (a legacy view's background
        work finishing after the close, #3232) would only sit in the queue.
        """
        if self._closed_sentinel_queued:
            return
        from .observability.tracing import phase

        with phase("send"):
            if (
                isinstance(msg, dict)
                and "_debug" in msg
                and isinstance(msg["_debug"], dict)
                and "turn_timing" in msg["_debug"]
            ):
                from .observability.tracing import stamp_send_timing

                t_send0 = time.perf_counter()
                json.dumps(msg, cls=DjangoJSONEncoder)
                stamp_send_timing(msg, (time.perf_counter() - t_send0) * 1000.0)
            self._put(msg)

    def _put(self, msg: Optional[Dict[str, Any]]) -> None:
        """``queue.put_nowait`` on the session's loop (#3128).

        The queue belongs to the stream's loop. With several event loops
        (``djust serve --loops N``), a put from another thread is handed over
        with ``call_soon_threadsafe``; otherwise it is a plain put, as before.
        """
        from .multiloop import is_multi_loop

        if self._outbound_overflowed and msg is not None:
            return  # the stream is ending; the client resyncs on reconnect (#3658)
        loop = self._loop
        if loop is not None and is_multi_loop() and loop.is_running():
            try:
                here: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
            except RuntimeError:
                here = None
            if here is not loop:
                # Sent in full and not recorded: a later on-loop push could be
                # enqueued ahead of this one. The next on-loop manifest goes out
                # in full too (#4307).
                if isinstance(msg, dict) and "parameter_contracts" in msg:
                    self._parameter_contract_sent = None
                if msg is None or not self._outbound_limit:
                    loop.call_soon_threadsafe(self.queue.put_nowait, msg)
                else:
                    # Measured here, counted on the session's loop (#3658).
                    size = len(json.dumps(msg, cls=DjangoJSONEncoder).encode("utf-8"))
                    loop.call_soon_threadsafe(self._put_measured, msg, size)
                return
        sent = None
        if msg is not None:
            # On the session's loop the elision and the enqueue are one step:
            # a manifest equal to the last one queued goes out as its digest.
            from djust._internal.transport.parameter_metadata import elide_sent_manifest

            msg, sent = elide_sent_manifest(self, msg)
            if self._outbound_limit and not self.queue.empty():
                # The stream is behind (#3658): count what waits, in bytes.
                size = len(json.dumps(msg, cls=DjangoJSONEncoder).encode("utf-8"))
                if self._put_measured(msg, size) and sent is not None:
                    self._parameter_contract_sent = sent
                return
        self.queue.put_nowait(msg)
        if sent is not None:
            self._parameter_contract_sent = sent

    def _put_measured(self, msg: Dict[str, Any], size: int) -> bool:
        """Queue *msg* counting its *size*, or end the stream past the limit (#3658).

        Runs on the session's loop. The head frame (the stream's next write)
        is not counted, so one large frame alone always goes. ``False`` when
        the frame was dropped.
        """
        if self._outbound_overflowed:
            return False
        if not self.queue.empty():
            pending = self.queue.backlog_bytes + size
            if pending > self._outbound_limit:
                self._end_slow_stream(pending)
                return False
        self.queue.put_sized(msg, size)
        return True

    def _end_slow_stream(self, pending: int) -> None:
        """The client is not reading: end its stream so it reconnects (#3658).

        The waiting frames are dropped and the close sentinel takes their
        place, so the stream ends as soon as it finishes the frame it is
        writing. ``EventSource`` then reconnects with the same id, and that
        mount is a ``reconnect`` turn that resynchronises the page; the
        stream's close runs the usual flush, linger and shutdown. Later
        pushes are dropped, as after ``shutdown()``.
        """
        logger.warning(
            "SSE client is not reading fast enough: %s bytes pending over the %s-byte "
            "outbound limit; ending the stream of session %s so it reconnects and resyncs",
            pending,
            self._outbound_limit,
            sanitize_for_log(self.session_id),
        )
        self._outbound_overflowed = True
        self.queue.clear()
        self.queue.put_nowait(None)

    def shutdown(self) -> None:
        """Signal the SSE stream generator to close the connection.

        Disposes the session's view with the WebSocket disconnect's teardown,
        ``release_root_view``. An explicit view goes through
        ``dispose_child_subtree`` (which cancels its background work); a legacy
        view has its uploads removed, its waiters closed and its embedded
        children unregistered (their waiters closed too, #3244), and its
        background work runs to completion as on the WebSocket (#3232). Either
        way its Rust live handles are dropped (#3239).
        Either way the session and runtime drop the view, so a late background
        result is discarded by the runtime's identity guard instead of
        rendering into a closed queue.
        """
        from djust._internal.transport.child_lifecycle import release_root_view

        self.active = False
        for slot in list(self._slots.values()):
            self._shutdown_slot(slot)
        self._slots.clear()
        # The tick and the queued pushes (#3809) go with the view.
        self.runtime.stop_server_work()
        view = self.view_instance
        if view is not None:
            self._untrack_presence(view)
            self._run_disconnected(view)
            # The WebSocket disconnect's teardown (#3232, #3239, #3244).
            release_root_view(view, navigation=False, reason="view_disconnect")
            self.view_instance = None
            self.runtime.view_instance = None
        self._put(None)  # None is the sentinel value
        self._closed_sentinel_queued = True

    def untrack_presence_at_close(self) -> None:
        """The stream closed: untrack every view's presence now, before the
        close's state flush (#4164), which can wait for the turn locks and a
        save; ``shutdown`` then skips them."""
        views = [self.view_instance, *(slot.view for slot in list(self._slots.values()))]
        for view in views:
            if view is not None:
                self._untrack_presence(view)
                # Held by this session until ``shutdown``: the id stays its own.
                self._presence_untracked.add(id(view))

    def _shutdown_slot(self, slot: Any) -> None:
        """The close of one view mounted beside the page view: ``shutdown``'s steps for it."""
        from djust._internal.transport.child_lifecycle import release_root_view

        slot.runtime.stop_server_work()
        view = slot.view
        if view is None:
            return
        self._untrack_presence(view)
        self._run_disconnected(view)
        release_root_view(view, navigation=False, reason="view_disconnect")
        slot.session.view_instance = None
        slot.runtime.view_instance = None

    def _run_disconnected(self, view: Any) -> None:
        """Run a closing view's ``disconnected()`` hook (#3007) without blocking the loop.

        ``shutdown()`` is synchronous and the hook may use the ORM, so on a loop
        thread the hook runs as a task on a worker thread, after ``shutdown``
        has released the view, as the presence untrack does (#3254): it must not
        rely on the view's uploads, waiters or children still being in place.
        With no running loop it runs inline, before the release. A view that
        never reached the connected phase costs nothing.
        """
        from djust._internal.transport.child_lifecycle import (
            awaiting_disconnected,
            run_view_disconnected,
        )

        if not awaiting_disconnected(view):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            run_view_disconnected(view)
            return
        task = loop.create_task(sync_to_async(run_view_disconnected)(view))
        self._disconnected_tasks.add(task)
        task.add_done_callback(self._disconnected_tasks.discard)

    def _untrack_presence(self, view: Any) -> None:
        """Untrack a closing view's presence without blocking the loop (#3254).

        ``untrack_presence`` broadcasts through the synchronous channel-layer
        API, which cannot run on a loop thread, so ``shutdown()`` (synchronous
        itself) schedules it onto a worker thread. ``_replace_view`` awaits it
        after the replacement has mounted; here the release runs at once on the
        loop thread and the untrack runs beside it, so a ``handle_presence_leave``
        hook must not rely on the view's uploads, waiters or children still
        being in place. With no running loop there is nothing to schedule
        onto: it runs inline. A view that never tracked presence costs nothing.

        Presence is one record per view (#3254), so this removes only this
        view's connection. An EventSource reconnect reuses the session id, but
        its new view joined under its own connection id: the old stream's late
        close cannot remove the user the reconnect just brought back.

        A backend on the old one-record-per-user contract shares one record
        between the old and new view, so there the #3313 guard still applies: a
        session that a same-owner reconnect has replaced under its id, or that
        a reconnect is still mounting to, is not untracked.
        """
        if not getattr(view, "_presence_tracked", False) or id(view) in self._presence_untracked:
            return
        from .presence import PresenceManager

        if _sse_session_superseded(self) and not PresenceManager.per_connection():
            return
        from djust._internal.transport.child_lifecycle import untrack_view_presence

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            untrack_view_presence(view)
            return
        task = loop.create_task(sync_to_async(untrack_view_presence)(view))
        self._presence_untrack_tasks.add(task)
        task.add_done_callback(self._presence_untrack_done)

    def _presence_untrack_done(self, task: "asyncio.Task[Any]") -> None:  # noqa: dead-method-allowed
        """Drop a finished untrack task and log how it failed, if it did."""
        self._presence_untrack_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "SSE: presence untrack for closed session %s failed: %s",
                sanitize_for_log(self.session_id),
                type(exc).__name__,
            )

    # ------------------------------------------------------------------ #
    # Interface for _validate_event_security
    # ------------------------------------------------------------------ #

    async def send_error(self, error: str, **kwargs: Any) -> None:
        """Push an error message to the SSE client.

        Built by the same ``build_error_frame`` as the WebSocket consumer's
        ``send_error``, so both transports handle debug fields in one place.
        """
        from .security.error_handling import build_error_frame

        self.push(build_error_frame(error, **kwargs))

    async def close(self, code: int = 1000) -> None:
        """Called by rate-limit logic to force-close the transport."""
        self.shutdown()


async def _dispatch_on_session_loop(
    session: "SSESession", request: HttpRequest, data: dict[str, Any]
) -> None:
    """``session.dispatch`` on the loop that owns the session (#3128).

    With one event loop, and whenever the POST arrived on the session's own
    loop, this is ``await session.dispatch(...)``. With several loops a POST
    accepted by another loop runs the dispatch on the session's loop, in a
    copy of this request's context. A diagnostics restriction the dispatch
    makes there (ADR-038 D-a) is carried back into this context, and its
    exception is re-raised here, so the caller's value-free error handling
    sees what it would have seen on one loop.
    """
    from .multiloop import is_multi_loop, run_on_loop

    loop = session._loop
    try:
        here: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - always called from a coroutine
        here = None
    if (
        not is_multi_loop()
        or loop is None
        or loop is here
        or loop.is_closed()
        or not loop.is_running()
    ):
        await session.dispatch(request, data)
        return

    from djust._internal.exposure.diagnostics import _details_allowed, diagnostics_allowed

    async def on_session_loop() -> tuple[Optional[Exception], bool]:
        # diagnostics_allowed() also applies owner slots registered there.
        try:
            await session.dispatch(request, data)
        except Exception as exc:  # noqa: BLE001 - re-raised on the caller's loop
            return exc, diagnostics_allowed()
        return None, diagnostics_allowed()

    error, allowed = await run_on_loop(loop, on_session_loop())
    if not allowed:
        _details_allowed.set(False)
    if error is not None:
        raise error


def _get_session(session_id: str) -> Optional["SSESession"]:
    """Return the SSESession for *session_id*, or None if not found."""
    return _sse_sessions.get(session_id)


def _request_user_pk(request: HttpRequest) -> Optional[Any]:
    """Authenticated user pk for *request*, or None for anonymous/no-auth."""
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return getattr(user, "pk", None)
    return None


def _request_session_key(request: HttpRequest) -> Optional[str]:
    """Django session key for *request*, or None when there is no session."""
    session = getattr(request, "session", None)
    if session is None:
        return None
    return getattr(session, "session_key", None)


def _request_owns_session(request: HttpRequest, session: "SSESession") -> bool:
    """Return True iff *request* is from the principal that created *session*.

    Owner-binding check shared by BOTH SSE POST endpoints (Finding #24 —
    don't duplicate, per the parallel-path-drift rule). The simplest correct
    rule:

      * Authenticated owner (``_owner_user_pk`` is not None): the POSTer must
        be authenticated as the SAME user pk.
      * Anonymous owner (``_owner_user_pk`` is None): the POSTer must present
        the SAME Django session key the stream-GET was bound to. (The GET
        forces a non-None session key for anonymous clients, so this binds the
        session to the browser session cookie.)

    A leaked ``session_id`` is therefore useless without also presenting the
    owner's auth/session cookie.
    """
    if session._owner_user_pk is not None:
        return bool(_request_user_pk(request) == session._owner_user_pk)
    # Anonymous owner: bound by session key (forced non-None at GET).
    if session._owner_session_key is None:
        # Defensive: an unbound session can't be owned by anyone.
        return False
    return _request_session_key(request) == session._owner_session_key


def _client_cap_key(request: HttpRequest) -> str:
    """Per-client key for the concurrency cap (Finding #25).

    Keyed by owner principal — authenticated user pk, else the anonymous
    Django session key (the same identity used for owner-binding, Finding #24)
    — falling back to client IP when neither is available.
    """
    user_pk = _request_user_pk(request)
    if user_pk is not None:
        return f"user:{user_pk}"
    session_key = _request_session_key(request)
    if session_key:
        return f"session:{session_key}"
    return f"ip:{_client_ip_from_request(request) or 'unknown'}"


def _count_sessions_for_client(cap_key: str) -> int:
    """Number of live registered sessions owned by *cap_key* (Finding #25)."""
    count = 0
    # A snapshot: with several event loops another loop's thread can register
    # or drop a session while this counts (#3128).
    for session in list(_sse_sessions.values()):
        if session._owner_user_pk is not None:
            key = f"user:{session._owner_user_pk}"
        elif session._owner_session_key:
            key = f"session:{session._owner_session_key}"
        else:
            key = f"ip:{session._client_ip or 'unknown'}"
        if key == cap_key:
            count += 1
    return count


def _client_ip_from_request(request: HttpRequest) -> Optional[str]:
    """Trustworthy client IP for the SSE transport.

    Defaults to ``REMOTE_ADDR``; ``X-Forwarded-For`` is honored only when
    ``DJUST_TRUSTED_PROXY_COUNT`` is set (peeled from the right). Shared with
    the WS path via :func:`djust._internal.transport.client_ip.resolve_client_ip` so the two
    transports can't drift (finding #5).
    """
    from djust._internal.transport.client_ip import resolve_client_ip

    return resolve_client_ip(
        request.META.get("HTTP_X_FORWARDED_FOR"),
        request.META.get("REMOTE_ADDR"),
    )


async def _flush_deferred_to_sse(view_instance: Any) -> None:
    """Drain ``self.defer(...)`` callbacks from the view and execute them.

    Mirrors :meth:`LiveViewConsumer._flush_deferred` for the SSE transport.
    Without this, ``defer()`` calls on a view served over SSE would
    accumulate in ``_deferred_callbacks`` indefinitely (slow leak +
    contract violation — Phoenix-parity says "after each render+patch").

    Sync callbacks run directly; async callbacks (``async def`` or
    coroutine-returning) are awaited inline. A failing callback logs at
    WARN with traceback and execution continues to the next callback —
    a deferred callback's failure must not break the SSE stream or the
    user's interactive flow.
    """
    if not view_instance:
        return
    if not hasattr(view_instance, "_drain_deferred"):
        return
    callbacks = view_instance._drain_deferred()
    # Defensive: same shape as ``LiveViewConsumer._flush_deferred`` —
    # guard against test mocks (Mock view returns Mock, not list) and
    # any legacy view that overrode ``_drain_deferred`` to return non-list.
    if not isinstance(callbacks, list) or not callbacks:
        return
    for callback, args, kwargs in callbacks:
        try:
            result = callback(*args, **kwargs)
            if inspect.iscoroutine(result):
                await result
        except Exception as exc:
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view_instance,),
                exc,
                "[djust SSE] Deferred callback %s on %s raised; continuing to next",
                getattr(callback, "__qualname__", repr(callback)),
                view_instance.__class__.__name__,
                level="warning",
                traceback=True,
            )


# ------------------------------------------------------------------ #
# Django Views
# ------------------------------------------------------------------ #


def _sse_origin_allowed(request: HttpRequest) -> bool:
    """
    SSE CSRF defense: apply djust's Origin policy to the request.

    This is the SSE transport's *real* CSRF protection — the same policy as
    the WebSocket transport's CSWSH check (:mod:`djust.security.origin`,
    #653): the Origin must be the request's own origin (scheme, host and port,
    the host validated against ALLOWED_HOSTS) or listed in
    ``DJUST_ALLOWED_ORIGINS`` / ``CSRF_TRUSTED_ORIGINS``. The client→server SSE
    endpoints are ``@csrf_exempt`` (no Django CSRF cookie/token), so without an
    Origin check a cross-origin page could drive a victim-cookie-authenticated
    SSE session (mount views, fire state-changing handlers) using
    ``credentials: include`` (Finding #7, CWE-352).

    Unlike the WebSocket handshake, a missing Origin is allowed here: a
    browser omits ``Origin`` on a same-origin GET such as the ``EventSource``
    stream request, and sends it on every cross-origin request, so an attacker
    page cannot drop it.
    """
    from django.core.exceptions import DisallowedHost

    from .security.origin import origin_rejection

    try:
        own_origin: Optional[str] = "%s://%s" % (request.scheme, request.get_host())
    except DisallowedHost:
        own_origin = None
    origin = request.META.get("HTTP_ORIGIN")
    return origin_rejection(origin, own_origin, allow_missing=True) is None


def _sse_content_type_is_json(request: HttpRequest) -> bool:
    """
    Defense-in-depth: require ``Content-Type: application/json`` on SSE POSTs.

    Closes the CORS *simple-request* bypass: a JSON body sent with
    ``Content-Type: text/plain`` is a CORS simple request that needs no preflight
    and can be sent cross-origin from an attacker page. Requiring a custom
    (non-simple) content type forces a CORS preflight cross-origin, which the
    attacker's page cannot satisfy. (The real djust client always POSTs
    ``application/json``.)
    """
    content_type = (request.content_type or "").lower()
    return content_type == "application/json"


def _protocol_reload_stream(reload: bool = True) -> HttpResponse:
    """A stream of one ``reload`` frame for an outdated client (#3658), then its end.

    ``reload=False`` (the breaker tripped, ``_protocol.note_refusal``): the
    stream ends with no frame.
    """
    response = HttpResponse(
        f"data: {json.dumps(reload_frame())}\n\n" if reload else "",
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache"
    response[PROTOCOL_HEADER] = str(PROTOCOL_VERSION)
    return response


class DjustSSEStreamView(View):
    """
    GET endpoint that establishes an SSE stream and mounts the LiveView.

    Query parameters
    ----------------
    view
        Dotted Python path to the LiveView class, e.g.
        ``myapp.views.DashboardView``. **Required.**

    Any additional query parameters are forwarded to ``mount(request, **kwargs)``.

    The response is ``text/event-stream``. Each event is a JSON-encoded djust
    protocol message on a single ``data:`` line followed by two newlines.
    Keepalive comments (``:``) are sent every 25 seconds to prevent proxy
    timeouts.
    """

    async def get(self, request: HttpRequest, session_id: str) -> HttpResponse:
        # ---- SSE CSRF defense: reject cross-origin handshakes (Finding #7) ----
        # Must run BEFORE creating/mounting the session: an attacker page driving
        # GET ?view=... would otherwise mount a LiveView as the victim via cookies.
        #
        # Known limitation (mirrors the WebSocket transport's missing-Origin
        # policy): a *no-Origin* cross-origin GET (e.g. via <img>/<iframe>/top-
        # nav, which send cookies but no Origin) still reaches session-create +
        # mount. This is acceptable because (a) the two-step CSRF attack is
        # broken at the POST step — every client->server POST is Origin-gated
        # below; (b) the attacker cannot read the opaque cross-origin
        # text/event-stream; and (c) the runtime mount path (dispatch_mount)
        # enforces the view-import allowlist + check_view_auth, so only
        # victim-authorized views mount and
        # only mount-time write side effects remain (the same residual as the
        # framework's HTTP GET-render path). Requiring an Origin on GET would
        # break legitimate non-browser SSE clients (curl, native).
        if not _sse_origin_allowed(request):
            logger.warning(
                "SSE: rejected stream GET from disallowed origin %s",
                sanitize_for_log(request.META.get("HTTP_ORIGIN", "")),
            )
            return HttpResponseForbidden("Origin not allowed")

        # Validate session_id is a valid UUID to prevent path traversal.
        # Use the canonical string form to break the taint chain from the URL parameter.
        try:
            session_id = str(uuid.UUID(session_id))
        except ValueError:
            return JsonResponse({"error": "Invalid session ID"}, status=400)

        view_path = request.GET.get("view")
        if not view_path:
            return JsonResponse({"error": "Missing required ?view= parameter"}, status=400)

        # #3658: an outdated (cached) bundle. The stream yields the reload frame
        # every client obeys, then ends; no session is created or mounted.
        if not client_protocol_ok(request.GET.get(PROTOCOL_QUERY_PARAM)):
            reload = await anote_refusal(session_key_of(getattr(request, "session", None)))
            logger.info(
                "SSE: stream GET from a client speaking protocol %s (server speaks %s): %s",
                sanitize_for_log(request.GET.get(PROTOCOL_QUERY_PARAM, "")),
                PROTOCOL_VERSION,
                "reload" if reload else "no reload (refused again within the breaker window)",
            )
            return _protocol_reload_stream(reload)

        # ---- Owner binding (Finding #24) ----
        # Capture the creating principal so event/message POSTs can be verified
        # against it. For anonymous clients, force a Django session key to exist
        # BEFORE reading it so the session is bound to the browser session
        # cookie (an unbound owner is unownable).
        # AuthenticationMiddleware's lazy user may load a database session.
        owner_user_pk = await sync_to_async(_request_user_pk)(request)
        owner_session_key = _request_session_key(request)
        if owner_user_pk is None and owner_session_key is None:
            django_session = getattr(request, "session", None)
            if django_session is not None:
                await sync_to_async(django_session.save)()
                owner_session_key = django_session.session_key

        # ---- Resource-exhaustion caps (Finding #25) + id ownership (#3164) ----
        # Reject (without allocating/registering a session) when the id is live
        # under another owner (409), the process is globally saturated (503) or
        # this client already holds too many live sessions (429). The slot is
        # RESERVED under the registry lock before the mount, so GETs still
        # mounting count against the caps; every exit below releases it or
        # converts it into the registration.
        cap_key = _client_cap_key(request)
        refusal = _reserve_sse_slot(
            cap_key, session_id, _owner_key(owner_user_pk, owner_session_key)
        )
        if refusal == "conflict":
            logger.warning(
                "SSE: rejected stream GET for session %s — the id is live under another owner",
                sanitize_for_log(session_id),
            )
            return JsonResponse({"error": "Session ID already in use."}, status=409)
        if refusal == "total":
            logger.warning(
                "SSE: global session cap reached (%d registered or mounting) — rejecting stream GET",
                _sse_load(),
            )
            return JsonResponse(
                {"error": "Server is at capacity. Please try again later."},
                status=503,
            )
        if refusal == "client":
            logger.warning(
                "SSE: per-client session cap reached for %s — rejecting stream GET",
                sanitize_for_log(cap_key),
            )
            return JsonResponse(
                {"error": "Too many concurrent SSE sessions for this client."},
                status=429,
            )
        reserved = True
        _begin_sse_mount(session_id)
        try:
            # Create the session and bind it to its owner. NOTE: not yet registered
            # in _sse_sessions — registration happens only after a successful mount
            # (Finding #25 register-after-mount), so an unauthorized/errored mount
            # leaves no POST-routable session behind.
            session = SSESession(session_id)
            session._client_ip = _client_ip_from_request(request)
            session._owner_user_pk = owner_user_pk
            session._owner_session_key = owner_session_key
            # A same-owner reconnect: order the new mount's saves after any
            # save the previous session's view still has running (#3212).
            previous = _sse_sessions.get(session_id)
            # An EventSource auto-reconnect re-requests the stream with the same
            # id: the mount runs as a ``reconnect`` turn (ADR-044; informational).
            session._mount_reconnect = previous is not None
            if previous is not None and _owner_identity(previous) == _owner_identity(session):
                _carry_save_ordering(previous.runtime, session.runtime)
            # Stash the REAL HTTP request so the runtime mounts against it (real
            # request.user / session / path for auth + object-perm) — the converged
            # runtime mount path reads it via SSESessionTransport.build_request
            # (#1887, ADR-022 Iter 1). Without this the runtime would synthesize a
            # userless RequestFactory request and deny every authenticated SSE view.
            from djust._internal.transport.sse_navigation import page_request

            # The shape the page GET hands handle_params(): a repeated key is
            # the list of its values, not its last value (#4125).
            from .mixins.request import _http_url_params

            mount_params = {
                k: v
                for k, v in _http_url_params(request).items()
                if k
                not in {"view", "_djust_url", "_djust_track_static", "_djust_tab", "_djust_islands"}
            }
            # #2966: dj-track-static over SSE. The stream GET is the mount (a later
            # POSTed mount frame is a no-op), and an EventSource auto-reconnect
            # re-requests this URL without posting anything, so the page's tracked
            # asset URLs ride the stream URL and are checked at this mount.
            track_static = request.GET.getlist("_djust_track_static")
            page_url = request.GET.get("_djust_url", request.path)
            session._request = await sync_to_async(page_request)(request, page_url, mount_params)

            # Mount the view through the shared ViewRuntime (#1887, ADR-022 Iter 1):
            # converges the legacy bespoke _sse_mount_view onto dispatch_mount, the
            # SAME spine the WS url_change path + the SSE /message/ endpoint already
            # use, so the SSE mount can no longer drift from the runtime (#1646).
            # dispatch_mount pushes "mount" (or "error"/"navigate") onto the queue
            # and sets runtime.view_instance only on a fully-successful mount; that
            # is the SSE 'mounted' gate (it replaces the legacy bool return).
            #
            # Data-dict shape mirrors the WS mount frame + the existing dispatch_*
            # callers: 'view' is the ?view= path; 'url' is the real request.path so
            # _resolve_url_kwargs extracts pk/slug pattern kwargs; 'params' carries
            # the query-string params the legacy path merged into mount_kwargs
            # (every GET item except the 'view' selector itself).
            from djust._internal.exposure.diagnostics import (
                diagnostic_scope,
                diagnostics_allowed,
                protected_http_outcome,
                protected_server_error,
                watch_diagnostic_owner,
            )

            # ADR-038 D-a: a failure escaping dispatch_mount for a nonlegacy view
            # (its mount scope carries the restriction here) gets a value-free 500;
            # a legacy failure propagates to Django exactly as before.
            protected_failure = False
            with diagnostic_scope():
                watch_diagnostic_owner(session.runtime, "view_instance")
                try:
                    await session.runtime.dispatch_mount(
                        {
                            "type": "mount",
                            "view": view_path,
                            "url": session._request.path_info,
                            "params": mount_params,
                            "track_static": track_static,
                            # The page's tab id (#4106), on the stream URL as
                            # the page URL is: the stream GET is the mount.
                            "tab": request.GET.get("_djust_tab"),
                            # #4525: the islands the page was sent after itself.
                            "islands": request.GET.get("_djust_islands"),
                        }
                    )
                except Exception as exc:
                    outcome = protected_http_outcome(exc)
                    if diagnostics_allowed() or outcome == "raise":
                        raise
                    protected_failure = True
                    del exc
                except BaseException:
                    # A client that went away mid-mount: Django cancels this
                    # task. The session is never registered, so nothing else
                    # would close it; release its server work now (#3885), as
                    # ``_mount_slot`` does for a view beside the page.
                    session.shutdown()
                    raise
            if protected_failure:
                session.shutdown()
                return cast(
                    HttpResponse,
                    await sync_to_async(protected_server_error)(request, logger, outcome),
                )
            mounted = session.runtime.view_instance is not None
            if mounted:
                reserved = False  # the registration below consumes it
                if not _register_sse_session(cap_key, session_id, session):
                    # Another owner registered this id while we were mounting.
                    session.shutdown()
                    logger.warning(
                        "SSE: rejected stream GET for session %s — the id is live under another owner",
                        sanitize_for_log(session_id),
                    )
                    return JsonResponse({"error": "Session ID already in use."}, status=409)
            else:
                # Failed/unauthorized/redirecting mount: do NOT register the session
                # (no POST can drive it; it isn't counted against the caps). The
                # stream below still drains the queued error/navigate message, then
                # closes promptly.
                session.shutdown()
        finally:
            _end_sse_mount(session_id)
            if reserved:
                _release_sse_slot(cap_key)

        guard = _StreamGuard(session_id, session if mounted else None)
        if mounted:
            guard.arm_deadline(_STREAM_START_DEADLINE_S)

        async def event_stream() -> AsyncIterator[str]:
            # #3164: everything after registration, the ack included, is inside
            # the try, so a client that reads the ack and goes away (the
            # generator is closed at that first yield) still unregisters.
            if not guard.start():
                return  # the response was closed before streaming began
            try:
                # Send connection acknowledgment immediately
                connect = {
                    "type": "sse_connect",
                    "session_id": session_id,
                    PROTOCOL_FIELD: PROTOCOL_VERSION,
                }
                yield f"data: {json.dumps(connect)}\n\n"

                # Drain any messages already queued before streaming begins (the
                # "mount"/"error"/"navigate" pushed synchronously above). When the
                # mount failed, shutdown() already queued the sentinel, so this
                # delivers the error/navigate even though session.active is False.
                ended = False
                while not session.queue.empty():
                    msg = session.queue.get_nowait()
                    if msg is None:
                        # The sentinel ends the stream even while the session
                        # is active (the outbound limit's close, #3658).
                        ended = True
                        break
                    yield f"data: {json.dumps(msg, cls=DjangoJSONEncoder)}\n\n"

                while session.active and not ended:
                    try:
                        msg = await asyncio.wait_for(
                            session.queue.get(), timeout=_KEEPALIVE_TIMEOUT
                        )
                        if msg is None:
                            # Sentinel: stream closed deliberately
                            break
                        yield f"data: {json.dumps(msg, cls=DjangoJSONEncoder)}\n\n"
                    except asyncio.TimeoutError:
                        # SSE keepalive comment — prevents proxy timeout
                        yield ": keepalive\n\n"
                        await session.sleep_idle_views()
            finally:
                # Closing: another owner may now take this id (#3164).
                session._stream_closed = True
                if mounted:
                    # Presence first: the flush below can wait for the turn
                    # locks and a save, and peers should see the leave now.
                    session.untrack_presence_at_close()
                    # Saved now, not after the linger: a reconnect in the
                    # linger reads the store (design: save frequency).
                    await _flush_session_states(session, "disconnect")
                    try:
                        # Linger briefly so in-flight event POSTs can still find
                        # the session (only meaningful for registered sessions).
                        if not session._skip_close_linger:
                            await _linger()
                    finally:
                        # Only our own session: a same-owner reconnect may have
                        # replaced it under this id (#3164).
                        _unregister_sse_session(session_id, session)
                        await _shutdown_closed_session(session)
                logger.debug("SSE: session %s closed", sanitize_for_log(session_id))

        response = StreamingHttpResponse(
            _SSEStream(event_stream(), guard),
            content_type="text/event-stream; charset=utf-8",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"  # Disable nginx buffering
        return response


@method_decorator(csrf_exempt, name="dispatch")
class DjustSSEMessageView(View):
    """
    POST endpoint for client -> server messages over the SSE transport
    (introduced in #1237).

    Accepts the same JSON envelope shape as a WebSocket frame::

        {"type": "mount", "view": ..., "params": ..., "url": ...}
        {"type": "event", "event": "increment", "params": {...}}
        {"type": "url_change", "params": {...}, "uri": "..."}

    Delegates to ``session.runtime.dispatch_message(body)`` which routes
    by type to the appropriate dispatch method on the shared runtime.

    Response body is always ``{"ok": true}`` — the actual DOM update (or
    error envelope) is pushed via the SSE stream.

    ``@csrf_exempt`` removes Django's CSRF check; the real CSRF defense is the
    **Origin allowlist** (``_sse_origin_allowed``) plus the ``application/json``
    content-type requirement — the same model as the WebSocket transport's CSWSH
    check (#653). The URL session_id is client-chosen and is NOT a CSRF token.
    See Finding #7 (CWE-352).
    """

    async def post(self, request: HttpRequest, session_id: str) -> HttpResponse:
        # ---- SSE CSRF defense (Finding #7): Origin allowlist + JSON content type ----
        if not _sse_origin_allowed(request):
            logger.warning(
                "SSE: rejected message POST from disallowed origin %s",
                sanitize_for_log(request.META.get("HTTP_ORIGIN", "")),
            )
            return HttpResponseForbidden("Origin not allowed")
        if not _sse_content_type_is_json(request):
            return JsonResponse({"error": "Content-Type must be application/json"}, status=415)
        if not request_protocol_ok(request):
            # #3658: an outdated (cached) bundle; a new client reloads on the 409.
            return cast(HttpResponse, mismatch_response())

        session = _get_session(session_id)
        if not session:
            return JsonResponse(
                {"error": "SSE session not found or expired. Please reload the page."},
                status=404,
            )

        # ---- Owner binding (Finding #24): the POSTer must own the session ----
        # The shared check (don't duplicate the rule — #1646). A leaked session_id must not let a third party drive
        # the mounter's view with the mounter's captured request.user.
        if not await sync_to_async(_request_owns_session)(request, session):
            logger.warning(
                "SSE: rejected message POST for session %s — requester is not the owner",
                sanitize_for_log(session_id),
            )
            return JsonResponse({"error": "forbidden", "code": "permission_denied"}, status=403)

        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({"error": "Request body must be valid JSON"}, status=400)

        if not isinstance(body, dict):
            return JsonResponse({"error": "Request body must be a JSON object"}, status=400)

        # Route through the shared runtime. Validation of frame-specific
        # shape (e.g., mount needs 'view') is handled by the runtime,
        # which pushes structured error envelopes onto the SSE queue.
        #
        # Stamp the LIVE POST request so an ``event`` frame routed through
        # dispatch_message → dispatch_event is authorized against the current
        # POSTer (SSESessionTransport.explicit_event_request, ADR-038); owner
        # binding above already ran, so this is the session owner's request.
        from djust._internal.exposure.diagnostics import (
            diagnostic_scope,
            diagnostics_allowed,
            protected_http_outcome,
            protected_server_error,
        )

        # ADR-038 D-a: live_redirect_mount replaces the view outside
        # dispatch_message; its nonlegacy failures arrive here restricted.
        protected_failure = False
        with diagnostic_scope():
            try:
                await _dispatch_on_session_loop(session, request, body)
            except Exception as exc:
                outcome = protected_http_outcome(exc)
                if diagnostics_allowed() or outcome == "raise":
                    raise
                protected_failure = True
                del exc
        if protected_failure:
            return cast(
                HttpResponse, await sync_to_async(protected_server_error)(request, logger, outcome)
            )
        return JsonResponse({"ok": True})


# ------------------------------------------------------------------ #
# URL patterns
# ------------------------------------------------------------------ #

from django.urls import path  # noqa: E402 — import here to keep module-level imports clean

sse_urlpatterns = [
    path("sse/<str:session_id>/", DjustSSEStreamView.as_view(), name="djust-sse-stream"),
    path(
        "sse/<str:session_id>/message/",
        DjustSSEMessageView.as_view(),
        name="djust-sse-message",
    ),
]
