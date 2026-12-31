"""
WebSocket consumer for LiveView real-time updates
"""

import asyncio
import collections
import inspect
import json
import msgpack
import time
import uuid
import weakref
import zlib
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Deque,
    Dict,
    List,
    Optional,
    Tuple,
)
from channels.generic.websocket import AsyncWebsocketConsumer

from djust._internal.transport.view_hooks import call_async_result
from djust._internal.transport.protocol import (
    MOUNT_VERBS,
    PROTOCOL_CLOSE_CODE,
    PROTOCOL_FIELD,
    PROTOCOL_VERSION,
    frame_protocol_ok,
    legacy_ws_cooldown,
    reload_frame,
)
from .serialization import DjangoJSONEncoder, fast_json_loads
from djust._internal.exposure.diagnostics import owned_diagnostic_scope
from .security import handle_exception, sanitize_for_log
from .config import config as djust_config
from .rate_limit import ConnectionRateLimiter, ip_tracker
from .websocket_utils import (
    _check_event_security,  # noqa: F401 - re-exported for tests
    _ensure_handler_rate_limit,  # noqa: F401 - re-exported for tests
    _safe_error,
)
from djust._internal.transport.view_lanes import ViewLane
from djust._internal.transport.view_slots import ViewSlot, valid_target_id
from djust._internal.transport.outbound_buffer import OutboundBuffer, outbound_buffer_limit
from djust._internal.transport.turn_ports import ConsumerTurnPort
from .turns import Turn, run_turn

if TYPE_CHECKING:
    pass


__all__ = [
    "LiveViewConsumer",
    "_check_event_security",
    "_ensure_handler_rate_limit",
]


# F23 (#1819 traversal fix) is now implemented once in
# ``djust.security.mount.validate_mount_url`` so the WebSocket, SSE, and
# ``ViewRuntime`` mount paths share a single validator and cannot drift
# (#1646). ``_validate_mount_url`` is kept as a module-level alias because
# existing tests and call sites reference it by this name.
from djust._internal.transport.ws_helpers import (  # noqa: F401
    logger,
    hotreload_logger,
    PRESENCE_AUTH_INTERVAL_S,
    _presence_clock,
    _MAX_DEFERRED_PUSHES,
    _CURRENT_EVENT,
    _ACTIVE_VIEW,
    _tenant_context,
    _binds_tenant_of,
    _consumer_turn,
    _bind_tenant,
    _IMMUTABLE_TYPES,
    _SERVER_TURN_LOCK_WAIT_S,
    _log_flush_answer_failure,
    _flush_states_of,
    _acquire_render_lock,
    _UPLOAD_STARTED,
    _UPLOAD_PROGRESS,
    _UPLOAD_FINISHED,
    _UPLOAD_FAILED,
    _live_upload_entry,
    _UPLOAD_EXPIRY_TASKS,
    WS_CLOSE_SLOW_CONSUMER,
    _CLOSE_FLUSH_TIMEOUT_S,
    _frame_size,
    _real_consumer,
    _is_send_after_close_error,
    _is_allowed_origin,
    _host_in_allowed_hosts,
    validated_host_from_scope,
    _should_expose_timing,
    _snapshot_assigns,
    _compute_changed_keys,
    _OffloadedTurn,
    _resolve_skip_render,
    _emit_liveview_server_error,
    _emit_full_html_update,
    render_embedded_child_html,
    _clear_live_handles,
    _echoed_ref,
    broadcast_render_text,
)
from djust._internal.transport.ws_uploads import (  # noqa: F401
    _ConsumerUploadsMixin,
)
from djust._internal.transport.ws_slots import (  # noqa: F401
    _ConsumerSlotsMixin,
)
from djust._internal.transport.ws_push import (  # noqa: F401
    _ConsumerPushMixin,
)
from djust.security.mount import validate_mount_url as _validate_mount_url  # noqa: F401
from djust.change_detection import deep_fingerprint  # noqa: F401
from asgiref.sync import sync_to_async  # noqa: F401


class LiveViewConsumer(
    _ConsumerUploadsMixin,
    _ConsumerSlotsMixin,
    _ConsumerPushMixin,
    ConsumerTurnPort,
    AsyncWebsocketConsumer,
):
    """
    WebSocket consumer for handling LiveView connections.

    This consumer handles:
    - Initial connection and session setup
    - Event dispatching from client
    - Sending DOM patches to client
    - Session state management
    - File uploads via binary WebSocket frames
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.view_instance: Optional[Any] = None
        self.session_id: Optional[str] = None
        self._view_group: Optional[str] = None
        self._presence_group: Optional[str] = None
        # Every presence group joined; a mount_batch can join several (#3202).
        self._presence_groups: set = set()
        # The presence-scope group of the view's presence key (#3095).
        self._presence_scope_group: Optional[str] = None
        self._tick_task = None
        # Hot View Replacement (v0.6.1): per-consumer dedup + version
        # counter. ``_hvr_last_reload_id`` drops duplicate broadcasts
        # within a rapid-save burst; ``_hvr_version`` increments on each
        # applied class swap and is echoed to the client for telemetry.
        self._hvr_version: int = 0
        self._hvr_last_reload_id: Optional[str] = None
        # The digest of the parameter-contract manifest this connection last
        # sent in full; an unchanged one is sent as its digest (#4307).
        self._parameter_contract_sent: Optional[str] = None
        # Consumer-owned monotonic VDOM wire version (#1788). This is the
        # SINGLE SOURCE OF TRUTH for the ``version`` field on every
        # client-checked outbound frame (patch / html_update / mount /
        # html_recovery). It is decoupled from the Rust view's internal
        # ``self.version`` (which ``_rust_view.reset()`` restarts at 0 on
        # baseline loss — e.g. a contract-discovery failure or a background
        # render's discarded baseline; the patch-compression fallback keeps
        # its baseline since #4229). Stamping the consumer
        # counter keeps the wire sequence strictly monotonic per-CONNECTION,
        # so a post-baseline-loss ``html_update`` still satisfies the client's
        # ``clientVdomVersion === data.version - 1`` check
        # (``static/djust/src/02-response-handler.ts:58``) and the client
        # accepts it directly without a ``request_html`` recovery round-trip.
        # SEPARATE from ``_hvr_version`` above (telemetry for ``hvr-applied``).
        self._last_sent_version: int = 0
        # Sticky LiveViews (Phase B): per-connection stash of preserved
        # sticky children staged in handle_live_redirect_mount BEFORE the
        # old view is torn down. Re-registered on the new parent after
        # its mount completes.
        self._sticky_preserved: Dict[str, Any] = {}
        # The other views on this socket (#3252): every view a ``mount`` frame
        # with a ``target_id`` or a ``mount_batch`` entry mounted, keyed by that
        # ``target_id``, each a full root view with its own runtime and
        # per-view state (see ``_view_slots``). The attributes above and
        # ``view_instance`` describe the page view, mounted without one.
        self._slots: Dict[str, "ViewSlot"] = {}
        # Sticky auto-detect (ADR-014): IDs that ``{% live_render sticky=True %}``
        # already re-registered onto the new parent during template render.
        # The post-render slot-scan reads this set and skips the second
        # ``_register_child`` call (which would ``ValueError``) while still
        # including the ID in the ``sticky_hold`` survivor list. Reset at
        # every ``_mount_page`` and ``handle_live_redirect_mount`` entry.
        self._sticky_auto_reattached: set[str] = set()
        # Render lock: serializes tick and event render operations so they
        # cannot concurrently access view_instance state or increment the
        # VDOM version. This prevents the version mismatch race in #560.
        self._render_lock = asyncio.Lock()
        # Track whether a user event is currently being processed so ticks
        # can yield priority to user interactions.
        self._processing_user_event = False
        # The view whose presence turn was last authorized, and when
        # (monotonic), or None: presence frames re-authorize at most every
        # ``PRESENCE_AUTH_INTERVAL_S`` (``_authorize_presence_turn``). Keyed by
        # the view, so a view mounted later never inherits the window.
        self._presence_authorized_at: Optional[Tuple[Any, float]] = None
        # The same window for upload chunks (``_authorize_upload``).
        self._upload_authorized_at: Optional[Tuple[Any, float]] = None
        # Set once Channels dispatches ``websocket.disconnect`` to us. The
        # ``__call__`` backstop (#3000) runs ``disconnect()`` itself only when
        # the dispatch loop died before that happened.
        self._disconnect_dispatched = False
        # server_push turns that found the session busy, replayed in order once
        # the render lock frees (#3001). See ``_defer_server_push``.
        self._deferred_pushes: Deque[Tuple[Any, Dict[str, Any]]] = collections.deque(
            maxlen=_MAX_DEFERRED_PUSHES
        )
        self._push_drain_task: Optional["asyncio.Task[None]"] = None
        # The queue the page view's frames run on while the socket hosts views
        # beside it (``_view_lanes``, #3252); None until a frame is queued.
        self._lane: Optional["ViewLane"] = None
        # Uploads whose register waits on a view's lane (ref -> the view's
        # consumer), and uploads stopped because a busy view had no room for
        # more of them (#3252).
        self._pending_uploads: Dict[str, Any] = {}
        self._aborted_uploads: Dict[str, Any] = {}
        # Uploads the rate limit stopped: ref -> how many more of its frames are ignored.
        self._rate_stopped_uploads: Dict[str, int] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Run the consumer; guarantee ``disconnect()`` cleanup (#3000).

        Channels dispatches messages one at a time from a single loop. If a
        handler raises, the exception leaves that loop, so a queued
        ``websocket.disconnect`` is never dispatched and ``disconnect()``
        never runs: presence, channel groups and the tick task all outlive
        the socket. uvicorn swallows its own ``ClientDisconnected`` here
        without logging, which is how such sessions went unnoticed. When the
        loop dies before the disconnect was dispatched, run the cleanup now,
        then re-raise so the server still sees the failure. Cancellation
        (server shutdown) is not intercepted.

        With ``DJUST_CONFIG["worker_threads"]`` on (#3074), the session is
        pinned to one thread of the worker pool for its lifetime: every
        thread-sensitive ``sync_to_async`` this consumer (and every task it
        spawns) makes runs on that thread. See ``djust.worker_pool``.
        """
        from .worker_pool import bind_session

        binding = bind_session()
        try:
            await super().__call__(scope, receive, send)
        except Exception:
            if not getattr(self, "_disconnect_dispatched", False):
                self._disconnect_dispatched = True
                try:
                    await self.disconnect(1011)
                except Exception as exc:  # noqa: BLE001 — cleanup must not mask the cause
                    # disconnect() runs application cleanup hooks (ADR-038).
                    self._log_view_hook_failure(
                        getattr(self, "view_instance", None),
                        exc,
                        "disconnect() cleanup after a failed dispatch loop raised",
                        traceback=True,
                    )
            raise
        finally:
            # The consumer is going away (a cancellation does not run
            # ``disconnect``): no view's queued turn outlives it (#3252).
            self._cancel_lanes()
            if binding is not None:
                binding.release()

    async def dispatch(self, message: Dict[str, Any]) -> None:
        """Channels' dispatch, minus one hop for ``server_push`` and
        ``db_notify`` with the pool on.

        Channels runs ``aclose_old_connections()``, a ``sync_to_async`` hop,
        before EVERY message. With the worker pool on (#3074) a
        ``server_push`` or (#4166) ``db_notify`` message skips that hop here:
        the turn runs Django's ``close_old_connections()`` itself, on the
        session's thread and before any hook can touch the database (inside
        the offloaded turn's single hop, or as the stock turn's first step).
        A push or notification that is skipped (the session's own broadcast,
        a user event in progress, the render lock held) or deferred does no
        DB work, so it needs no check. Every other message, and every message with the
        pool off, goes through Channels unchanged.
        """
        msg_type = message.get("type")
        if msg_type in ("server_push", "db_notify"):
            from .worker_pool import offload_enabled

            if offload_enabled():
                if msg_type == "server_push":
                    await self.server_push(message)
                else:
                    await self.db_notify(message)
                return
        elif msg_type == "websocket.receive":
            # Pool on (#3095): the connection check is deferred to the
            # session's thread, which runs it before its next task, instead
            # of costing an event-loop hop per frame.
            from .worker_pool import mark_db_check_due

            if mark_db_check_due():
                await self.websocket_receive(message)
                return
        await super().dispatch(message)

    async def websocket_disconnect(self, message: Dict[str, Any]) -> None:
        """Record that the disconnect reached us, then run Channels' handler."""
        self._disconnect_dispatched = True
        try:
            await super().websocket_disconnect(message)
        except Exception:
            # Channels' handler can fail before it calls disconnect() (a
            # group_discard error). Let the __call__ backstop run the cleanup
            # then; never run a disconnect() that already started twice.
            if not getattr(self, "_disconnect_entered", False):
                self._disconnect_dispatched = False
            raise

    def _origin_token(self) -> Optional[str]:
        """What a push sent from one of this socket's handlers is tagged with (#1677).

        The channel name for the page view. A view mounted beside it adds its
        ``target_id``, so a push from a handler of one view to another view
        of the same socket is delivered, and only a view's push to itself is
        skipped as its own self-broadcast.
        """
        name = getattr(self, "channel_name", None)
        target = getattr(self, "target_id", None)
        return f"{name}|{target}" if name and target else name

    # ------------------------------------------------------------------ #
    # #3658 (TC9): one ``render`` frame per turn result. The view's queued
    # effects (push events, flash, page metadata, layout, navigation) ride in
    # its ``effects`` list, drained once in the canonical order
    # (``djust._internal.render.render_frame``). After the frame the ``defer()`` callbacks
    # run; whatever they queued goes out in one effects-only frame
    # (``source: "deferred"``).
    # ------------------------------------------------------------------ #

    async def _send_render(self, frame: Dict[str, Any], *views: Any, finish: bool = True) -> None:
        """Send ``frame`` as a ``render`` frame carrying the queued effects.

        ``frame`` holds the frame's fields (a legacy ``type`` key, if any, is
        dropped). ``views`` are drained root first (default: the page view).
        ``finish`` runs the ``defer()`` callbacks and sends their effects.
        """
        from djust._internal.render.render_frame import (
            adrain_effects,
            raise_collected,
            render_frame,
        )

        fields = {k: v for k, v in frame.items() if k not in ("type", "effects")}
        errors: List[BaseException] = []
        effects = list(frame.get("effects") or []) + await adrain_effects(
            *(views if views else (self.view_instance,)), errors=errors
        )
        await self.send_json(render_frame(effects=effects, **fields))
        # A layout that failed under DEBUG is re-raised once the frame (its
        # DOM part and the other effects) has gone out.
        raise_collected(errors)
        if finish:
            await self._finish_turn_effects()

    async def _send_effects(
        self,
        source: str,
        *views: Any,
        kinds: Optional[Tuple[str, ...]] = None,
    ) -> bool:
        """Send the queued effects in one effects-only ``render`` frame.

        Nothing is sent when nothing is queued. ``views`` default to the page
        view; ``kinds`` limits the drain (``flush_push_events()`` sends only
        ``push_event``). Returns whether a frame was sent.
        """
        from djust._internal.render.render_frame import (
            adrain_effects,
            raise_collected,
            render_frame,
        )

        errors: List[BaseException] = []
        effects = await adrain_effects(
            *(views if views else (self.view_instance,)), kinds=kinds, errors=errors
        )
        if effects:
            await self.send_json(render_frame(source=source, effects=effects))
        raise_collected(errors)
        return bool(effects)

    async def _finish_turn_effects(self) -> None:
        """Run the ``defer()`` callbacks, then send what they queued (§2.4)."""
        await self._flush_deferred()
        await self._send_effects("deferred")

    async def _flush_deferred(self) -> None:
        """Drain and execute callbacks queued via :meth:`LiveView.defer`.

        Wire-in pattern: this method is called from two locations —
        (a) inside :meth:`_send_update` itself (alongside the other
        ``_flush_*`` methods), and (b) at every per-handler post-render
        site that already calls ``_flush_pending_layout`` (10 sites).
        The (b) sites are technically redundant when (a) preceded — the
        drain is idempotent on an empty queue — but they preserve
        symmetry with the existing ``_flush_*`` family which has the same
        redundancy. Removing only ``_flush_deferred``'s (b) wiring would
        create asymmetry that future contributors would re-introduce.
        See post-merge follow-up Action #163 for a milestone-level
        cleanup that drops all redundant ``_flush_*`` calls together.

        Runs **after** every other post-render flush (push events, flash,
        page metadata, layout) so deferred callbacks observe the
        post-patch state. Phoenix-style ``send(self(), :foo)`` semantics —
        useful for telemetry, post-render cleanup, or follow-up side
        effects that should fire after the user sees the change.

        Each callback is invoked in a try/except. Sync callbacks run
        directly; async callbacks (``async def`` or coroutine-returning)
        are awaited inline. A failing deferred callback logs at WARN with
        full traceback and continues to the next — a deferred callback's
        failure must not break the WebSocket connection or the user's
        interactive flow.

        Does NOT trigger a re-render after callbacks complete; if a
        callback needs to re-render, the caller should use
        :meth:`AsyncWorkMixin.start_async` instead.
        """
        if not self.view_instance:
            return
        if not hasattr(self.view_instance, "_drain_deferred"):
            return
        callbacks = self.view_instance._drain_deferred()
        # Defensive: same shape as ``_flush_flash`` — guard against test
        # mocks (a ``Mock`` ``view_instance`` returns a ``Mock``, not a
        # list) and any legacy view that overrode ``_drain_deferred`` to
        # return non-list.
        if not isinstance(callbacks, list) or not callbacks:
            return
        for callback, args, kwargs in callbacks:
            try:
                result = callback(*args, **kwargs)
                # Async callbacks: await inline. Mirrors the inspect-based
                # detection used elsewhere (e.g. async event handlers).
                if inspect.iscoroutine(result):
                    await result
            except Exception as exc:
                view = self.view_instance
                self._log_view_hook_failure(
                    view,
                    exc,
                    "[djust] Deferred callback %s on %s raised; continuing to next",
                    getattr(callback, "__qualname__", repr(callback)),
                    view.__class__.__name__,
                    level="warning",
                    traceback=True,
                )

    async def _send_child_update(
        self,
        view_id: str,
        patches: list,
        version: int,
    ) -> None:
        """Send a VDOM patch frame targeted at a specific child view.

        Phase A of Sticky LiveViews introduces the ``child_update`` wire
        frame: the client's ``45-child-view.ts`` module scopes the patches
        to the child's subtree (selector
        ``[dj-view][data-djust-embedded="..."]``) so patch coordinates
        don't collide with the parent view's VDOM.

        Phase B added the sibling ``sticky_update`` frame for sticky
        preservation across live_redirect (see :meth:`_send_sticky_update`).

        Args:
            view_id: The child's ``view_id`` as assigned by
                ``StickyChildRegistry._assign_view_id``.
            patches: VDOM patch list, same shape as ``html_update``.
            version: Child-local VDOM version number.
        """
        await self.send_json(
            {
                "type": "child_update",
                "view_id": view_id,
                "patches": patches,
                "version": version,
            }
        )

    async def _send_sticky_update(
        self,
        view_id: str,
        patches: list,
        version: int,
    ) -> None:
        """Send a VDOM patch frame targeted at a preserved sticky child.

        Phase B of Sticky LiveViews. ``sticky_update`` is the sibling of
        ``child_update`` (Phase A) — same ``{view_id, patches, version}``
        shape, but the client scopes the patches to the sticky subtree
        (``[dj-sticky-view="<id>"]``) via the new
        ``applyPatches(patches, rootEl)`` variant rather than the parent
        view's root. This lets the sticky child re-render without
        colliding with the parent's VDOM coordinates.

        Args:
            view_id: The sticky child's ``sticky_id`` (also its
                ``view_id`` on the parent registry).
            patches: VDOM patch list, same shape as ``html_update``.
            version: Per-child VDOM version number; tracked on the client
                via ``clientVdomVersions: Map<view_id, number>``.
        """
        await self.send_json(
            {
                "type": "sticky_update",
                "view_id": view_id,
                "patches": patches,
                "version": version,
            }
        )

    async def _flush_all_pending(self, source: str = "deferred") -> None:
        """End a turn that sent no ``render`` frame of its own.

        Sends the page view's queued effects (if any) as one effects-only
        frame tagged ``source``, then runs the ``defer()`` callbacks and sends
        their effects. After a ``render`` frame this is a no-op unless
        something queued more in between: every turn-end path calls it, so no
        path can drop a queued command (#1643).
        """
        await self._send_effects(source)
        await self._finish_turn_effects()

    async def send_error(self, error: str, **context: Any) -> None:
        """
        Send an error response to the client with consistent formatting.
        Also emits the liveview_server_error signal for monitor integrations.

        In DEBUG mode, includes additional fields for developer diagnostics:
        - ``debug_detail``: unsanitized error message
        - ``traceback``: abbreviated traceback (last 3 frames)
        - ``hint``: actionable suggestion when available
        """
        from .security.error_handling import build_error_frame

        response = build_error_frame(error, **context)
        await self.send_json(response)
        _emit_liveview_server_error(getattr(self, "view_instance", None), error, context)

    async def _dispatch_async_work(self, event_name: Any = _CURRENT_EVENT) -> None:
        """
        Check if the handler scheduled background work via start_async().

        ``event_name`` labels the result frames so the client clears the
        right loading state. It defaults to the current user event; the
        server-originated turns (tick, server_push, db_notify) pass ``None``,
        since no client loading state belongs to them (#2955).

        If _async_tasks is set, spawn each callback as an asyncio task
        so they run after the current response is sent to the client.
        When each callback completes, re-render and send updated patches.
        """
        if not self.view_instance:
            return

        from .mixins.async_work import spawn_async_task

        if event_name is _CURRENT_EVENT:
            event_name = getattr(self, "_current_event_name", None)

        # Explicit child work a server-originated turn's hook queued (tick,
        # server_push, db_notify) runs under each child's owned, authorized
        # path, as the runtime does after its own turns (ADR-038 E3-3).
        runtime = getattr(self, "_runtime", None)
        if runtime is not None and runtime.view_instance is self.view_instance:
            runtime._dispatch_explicit_child_queues(event_name)

        tasks = getattr(self.view_instance, "_async_tasks", None)
        if tasks:
            # Spawn all pending tasks. Each is recorded as running until it
            # finishes, so cancel_async_all() can mark it cancelled (#2969).
            for task_name, (callback, args, kwargs) in list(tasks.items()):
                spawn_async_task(
                    self.view_instance,
                    task_name,
                    callback,
                    self._run_async_work(task_name, callback, args, kwargs, event_name=event_name),
                )
            # Clear all scheduled tasks
            self.view_instance._async_tasks = {}

    async def _run_async_work(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        """Run a start_async callback as an ``async``/``start`` turn (ADR-044).

        The turn chain runs before the callback starts; the result is handled
        in a nested ``async``/``result`` turn under the render lock. See
        :meth:`_run_async_work_body`.
        """
        await self._async_start_turn(
            self.view_instance, task_name, callback, args, kwargs, event_name
        )

    @_consumer_turn("async", "start", locked=False)
    async def _async_start_turn(
        self,
        view: Any,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        await self._run_async_work_body(task_name, callback, args, kwargs, event_name)

    @_consumer_turn("async", "result")
    async def _async_result_turn(
        self, view: Any, task_name: str, complete: Callable[[], Awaitable[None]]
    ) -> None:
        """Handle a background result as an ``async``/``result`` turn (lock held)."""
        await complete()

    async def _run_async_work_body(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        """
        Execute a start_async callback in a thread, then re-render the view.

        This runs after the initial response has been sent (with loading state).
        When the callback completes, render_with_diff is called and the result
        is sent to the client, completing the loading cycle.

        Updates are tagged with ``source="async"`` so the client can buffer
        them during pending user event round-trips (event sequencing #560).

        If the task was cancelled via cancel_async(), the re-render is skipped.

        Args:
            task_name: Name of the task being executed (for tracking/cancellation).
            callback: The callback function to execute.
            args: Positional arguments for the callback.
            kwargs: Keyword arguments for the callback.
            event_name: The event that triggered this async work. Included in
                the response so the client can clear the correct loading state.
        """
        # Bind the mounted view to a non-None local. Background work runs after
        # mount; if the view was torn down (view_instance nulled) there is nothing
        # to re-render — return early (behavior-equivalent to the existing
        # hasattr(None, ...) == False short-circuits, and the unguarded
        # render_with_diff below would otherwise require a non-None view).
        view = self.view_instance
        if view is None:
            return

        # Check if task was cancelled before starting
        from .mixins.async_work import consume_async_cancel, run_async_callback

        if consume_async_cancel(view, task_name):
            logger.debug("Async task %s was cancelled, skipping execution", task_name)
            await self._settle_cancelled_async(view, event_name)
            return

        # The callback starts only under current authority. Under the render
        # lock: the check stashes, then pops, the view's authorized request,
        # which a lock-holding turn may be relying on.
        async with self._render_lock:
            if self.view_instance is not view:
                return
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
            finally:
                self._end_explicit_turn(view)
            # cancel_async() may have arrived while this waited for the
            # lock: the callback must not start then either (#2969).
            cancelled_now = consume_async_cancel(view, task_name)
        if cancelled_now:
            logger.debug("Async task %s was cancelled, skipping execution", task_name)
            await self._settle_cancelled_async(view, event_name)
            return

        result = None
        error = None

        try:
            # Dispatch through the ONE shared helper so the sync/async handling
            # can never drift from the runtime twin (#2020, #2016 / #1646). It
            # awaits an async callback directly and thread-dispatches a sync one
            # (with the legacy coroutine-return unwrap for pre-v0.4.2 callbacks).
            result = await run_async_callback(callback, args, kwargs, owner=view)

            # Teardown identity-guard (#1940, #245/#1198 commit-or-rollback /
            # identity-guard class). The callback above is the FIRST await in
            # this detached ``ensure_future`` task; during that await window
            # ``disconnect`` (-> ``view_instance = None``) and
            # ``handle_live_redirect_mount`` / a re-mount (-> ``view_instance``
            # reassigned to a NEW view) can run. ``view`` was captured BEFORE the
            # await (line ~1122), so once control returns here the mount this
            # task was rendering for may be gone or replaced. Re-validate that the
            # consumer's LIVE view is still the captured one before any state
            # mutation (``handle_async_result``) or render-send. If it changed,
            # drop the completed work's re-render — every alternative is wrong:
            # origin/main re-read ``self.view_instance`` LIVE (AttributeError on
            # disconnect, or NEW-view contamination on re-mount); capturing and
            # blindly writing the OLD view contaminates a torn-down/replaced view
            # (#1939). The only correct action post-teardown is to stop. Cheap
            # identity check; no new consumer state. NOTE: cancellation mid-thread
            # cannot stop the worker (``sync_to_async`` runs in a thread pool), so
            # an identity-guard here — not task cancellation — is the right cure.
            if self.view_instance is not view:
                logger.debug(
                    "Async task %s completed after view teardown/re-mount; "
                    "dropping stale re-render",
                    task_name,
                )
                return

            # Check if task was cancelled during execution
            if consume_async_cancel(view, task_name):
                logger.debug("Async task %s was cancelled, skipping re-render", task_name)
                await self._settle_cancelled_async(view, event_name)
                return

            # Serialise on the SAME lock server_push / db_notify / _tick_once
            # use, and for the same reason: the render helper documents that its
            # caller must already hold it, and the PyO3 view's VDOM baseline is
            # not thread-safe (#2830).
            #
            # Unlike those paths this one WAITS rather than taking a bounded
            # wait and skipping: a skipped async render is an async result the
            # client never receives, whereas a delayed one still lands.
            async with self._render_lock:

                async def complete() -> None:
                    if self.view_instance is not view:
                        return
                    if not await self._authorize_explicit_consumer_turn(view):
                        return
                    # Call handle_async_result if defined (success path) — INSIDE
                    # the lock (#2840): a handler that mutates view state (the
                    # documented pattern — set ``self.result`` / ``self.error`` so
                    # the re-render displays it) must not interleave with a
                    # concurrent lock-holding render of the same view. The extra
                    # lock hold-time matches what ``_flush_all_pending`` below
                    # already contributes (user deferred callbacks run inline
                    # under the lock); the documented "an async render must not
                    # be slow" trade covers the handler too. Ordering: the
                    # handler still runs BEFORE the identity re-check below
                    # (mirrors the error arm), so a view torn down mid-handler
                    # still gets its user callback — only the stale re-render is
                    # dropped.
                    if hasattr(view, "handle_async_result"):
                        await call_async_result(
                            view, view.handle_async_result, task_name, result=result, error=None
                        )

                    # Identity re-check INSIDE the lock (#1940): the guard above ran
                    # before the unbounded handler + render wait, during which the
                    # view can be torn down or replaced. Rendering the stale view
                    # would bump the connection-wide version and overwrite
                    # _recovery_html with old-view HTML. (The wait's cost to the
                    # tick / broadcast paths is documented on the error arm below.)
                    if self.view_instance is not view:
                        return
                    # Re-render and send patches (mirrors the server_push path).
                    # A result that changed nothing renders and sends nothing
                    # (#4123); its pending work is still flushed.
                    rendered = await self._render_background(view, skip_unchanged=True)
                    if rendered is None:
                        return
                    if rendered.unchanged:
                        await self._flush_all_pending("async")
                        return
                    html, patches = rendered.html, rendered.patches

                    if patches is not None:
                        patch_list = fast_json_loads(patches) if patches else []
                        # Refresh the recovery baseline so a later request_html (e.g.
                        # an async-triggered patch that fails on the client) has fresh
                        # HTML to serve. Mirrors ``dispatch_event`` and server_push (#1202).
                        # Without this, an html_recovery that already consumed
                        # _recovery_html leaves it None, the next request_html returns
                        # "Recovery HTML unavailable", and the client freezes at the
                        # transitional state even though the backend advanced (#1636).
                        # Stamp the consumer-owned wire version (#1788), discarding the
                        # Rust ``version`` for the wire, AND arm recovery in one step so
                        # _recovery_version == this frame's version (#1817).
                        version = self._next_version_armed(html)
                        await self._send_update(
                            patches=patch_list,
                            version=version,
                            event_name=event_name,
                            source="async",
                            **rendered.send_fields,
                        )
                    else:
                        # Full HTML fallback
                        # The fallback sends the full render to the client, so the
                        # recovery baseline must track it too (#1636). Consumer-owned
                        # wire version + recovery arm in one step (#1788, #1817).
                        version = self._next_version_armed(html)
                        await self._send_update(
                            html=rendered.content,
                            version=version,
                            event_name=event_name,
                            source="async",
                            **rendered.send_fields,
                        )

                    await self._flush_all_pending("async")

                await self._async_result_turn(view, task_name, complete)

        except Exception as e:
            error = e
            self._log_view_hook_failure(
                view,
                e,
                "[djust] Error in start_async callback '%s' on %s",
                task_name,
                view.__class__.__name__ if view else "?",
                traceback=True,
            )

            # Teardown identity-guard on the ERROR path too (#1940). A callback
            # that RAISES jumps straight here, skipping the success-path guard
            # above — but the same await-window teardown applies: the callback's
            # own await(s) (or the ``sync_to_async`` dispatch) can interleave a
            # disconnect / re-mount. The error-state ``handle_async_result`` +
            # re-render below must not write against a torn-down / replaced view.
            if self.view_instance is not view:
                logger.debug(
                    "Async task %s errored after view teardown/re-mount; "
                    "dropping stale error re-render",
                    task_name,
                )
                return

            # Error path: let handle_async_result (if defined) record the error,
            # then re-render. The frame is sent even without a handler: the turn
            # announced ``async_pending`` (#2963), and this frame is what ends
            # the client's loading state. Only when a handler ran may a result
            # that changed nothing skip its render and frame (#4123): the
            # handler had its chance to record the failure, and a work-less
            # page then has nothing new to show.
            try:
                # Re-render to show error state
                # Same lock as the success arm, the event path and the tick
                # path (#2830). This arm does the SAME render +
                # version-allocate + send, so leaving it lock-free kept a
                # server-initiated ``source="async"`` frame — the #2829
                # enabler — racing an event-path render. Reachable whenever a
                # callback raises.
                #
                # #2840: the handler await sits INSIDE the lock too (both
                # arms) — its error-state mutation must not interleave with
                # a concurrent lock-holding render. Ordering is preserved
                # (handler → identity re-check → re-render): the re-check
                # deliberately runs AFTER the handler so a view torn down
                # mid-handler still gets its user error callback — only the
                # stale re-render is dropped.
                #
                # Cost, recorded because it is a deliberate trade: this WAITS
                # unboundedly, so a slow render holds the lock while the tick
                # and broadcast paths — bounded 0.1s wait, SKIP on timeout —
                # drop their renders for that window (a stateful tick handler
                # loses the work, not just latency). That matches the
                # documented contention philosophy (db_notify's note), but it
                # is why an async render must not be slow.
                async with self._render_lock:

                    async def complete_error() -> None:
                        if self.view_instance is not view:
                            return
                        if not await self._authorize_explicit_consumer_turn(view):
                            return
                        if hasattr(view, "handle_async_result"):
                            await call_async_result(
                                view, view.handle_async_result, task_name, result=None, error=error
                            )

                        # Identity re-check INSIDE the lock: the guard above ran
                        # before an UNBOUNDED wait (now handler + render), during
                        # which the view can be torn down or replaced (#1940).
                        # Rendering the stale view would bump the
                        # connection-wide version and overwrite _recovery_html
                        # with old-view HTML.
                        if self.view_instance is not view:
                            return
                        await self._send_async_render(
                            view,
                            event_name,
                            skip_unchanged=hasattr(view, "handle_async_result"),
                        )

                    await self._async_result_turn(view, task_name, complete_error)

            except Exception as exc:
                self._log_view_hook_failure(
                    view,
                    exc,
                    "[djust] Error in handle_async_result for task '%s'",
                    task_name,
                    traceback=True,
                )

    async def _send_async_render(
        self, view: Any, event_name: Optional[str], *, skip_unchanged: bool = False
    ) -> None:
        """Render ``view`` and send it as a ``source="async"`` frame.

        The caller holds ``_render_lock``. Shared by the error arm of
        :meth:`_run_async_work` and :meth:`_settle_cancelled_async`. Arms
        recovery so ``_recovery_version`` tracks this frame (#1817).

        ``skip_unchanged`` (#4123): render and send nothing when nothing
        changed since the last render. The error arm passes it only when a
        ``handle_async_result`` ran; the cancelled settle never does, since
        its frame is what ends the event's loading state.
        """
        rendered = await self._render_background(view, skip_unchanged=skip_unchanged)
        if rendered is None or rendered.unchanged:
            return
        html, patches = rendered.html, rendered.patches
        if patches is not None:
            patch_list = fast_json_loads(patches) if patches else []
            await self._send_update(
                patches=patch_list,
                version=self._next_version_armed(html),
                event_name=event_name,
                source="async",
                **rendered.send_fields,
            )
        else:
            await self._send_update(
                html=rendered.content,
                version=self._next_version_armed(html),
                event_name=event_name,
                source="async",
                **rendered.send_fields,
            )

    async def _settle_cancelled_async(self, view: Any, event_name: Optional[str]) -> None:
        """End the loading state a cancelled task's event announced (#2963).

        The event's reply carried ``async_pending: true``, so the client keeps
        the event's loading state until a ``source="async"`` frame naming the
        event arrives. A cancelled task skips its result, so send that frame
        here with the view's current state. Work no event owns
        (``event_name`` None: tick / push / notify turns) announced nothing
        and sends nothing.
        """
        if event_name is None:
            return
        try:
            async with self._render_lock:
                if self.view_instance is not view:
                    return
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                await self._send_async_render(view, event_name)
                await self._flush_all_pending("async")
        except Exception as exc:  # noqa: BLE001 — a settle frame must never raise out of a task
            self._log_view_hook_failure(
                view,
                exc,
                "[djust] Error settling cancelled async task for %s",
                sanitize_for_log(event_name),
                traceback=True,
            )

    def _next_version(self) -> int:
        """Single source of truth for the outbound VDOM wire version (#1788).

        Monotonic per-CONNECTION; decoupled from the Rust view's ``self.version``
        (which ``_rust_view.reset()`` restarts at 0 on baseline loss — e.g. a
        contract-discovery failure; the patch-compression fallback keeps its
        baseline since #4229). Every client-checked frame stamps THIS so the
        wire sequence stays strictly monotonic across a Rust baseline reset, and
        a post-baseline-loss ``html_update`` still satisfies the client's
        ``clientVdomVersion === data.version - 1`` check — no ``request_html``
        recovery round-trip.

        Uses ``getattr`` for the read so consumers built via a partial
        constructor (test fakes that override ``__init__``, or any edge path
        that bypasses the base ``__init__``) still get a valid monotonic
        sequence starting at 1.
        """
        self._last_sent_version = getattr(self, "_last_sent_version", 0) + 1
        return self._last_sent_version

    def _arm_recovery(self, html: str) -> None:
        """Arm the on-demand VDOM recovery baseline.

        Single source of truth for the ``request_html`` recovery state
        (``_recovery_html`` / ``_recovery_version``). Every render-send path —
        ``dispatch_event``, ``server_push``, ``_run_async_work`` — calls this after
        rendering so the baseline can never drift between paths. Hand-copying the
        two-line assignment is exactly how the async path was missed in #1639;
        centralizing it here (#1645) makes a new send path inherit correct arming
        by calling one method. The one-time clear (``_recovery_html = None`` in
        ``handle_request_html``) is the only other writer.

        The recovery version is the consumer's CURRENT ``_last_sent_version``
        (#1788) — NOT a Rust version. Recovery (``html_recovery``) sets
        ``clientVdomVersion = data.version`` directly on the client
        (``static/djust/src/03-websocket.ts:727``), so the recovery frame MUST
        carry the consumer version of the frame it replaces. The canonical call
        ordering at every arming site is therefore: allocate ``v`` from
        ``_next_version()`` FIRST, THEN arm recovery (which captures
        ``_last_sent_version == v``), THEN send the frame with ``version=v``.
        """
        # Optional: cleared to None on one-time use (the recovery clear at the
        # request_html path), so the attribute is str | None across its lifetime.
        self._recovery_html: Optional[str] = html
        self._recovery_version = getattr(self, "_last_sent_version", 0)
        self._recovery_contracts: Optional[bytes] = None
        view = getattr(self, "view_instance", None)
        # An event turn that sent patches only left the page unserialized
        # (``html == ""``): recovery serializes the tree committed at this
        # Rust version, if the view is still there (``_deferred_html``).
        from djust._internal.render.deferred_html import deferred_version

        self._recovery_deferred: Optional[int] = (
            deferred_version(view) if not html and view is not None else None
        )
        try:
            self._recovery_owner = weakref.ref(view) if view is not None else None
        except TypeError:
            # Partial consumer test doubles can use non-weakrefable owners.
            self._recovery_owner = None

    def _capture_recovery_contracts(self, frame: Dict[str, Any]) -> None:
        """Detach metadata from the exact parent render frame armed for recovery."""
        if (
            frame.get("type") == "render"
            and frame.get("view_id") is None
            and frame.get("version") == getattr(self, "_recovery_version", None)
            and "parameter_contracts" in frame
        ):
            # Held for the life of the connection, once per view: a
            # deduplicated manifest (wire v2, #4307), compressed (#4189); it
            # is inflated only on the rare html_recovery request.
            self._recovery_contracts = zlib.compress(
                json.dumps(
                    {
                        "parameter_contracts": frame["parameter_contracts"],
                        "parameter_contract_view": frame["parameter_contract_view"],
                    }
                ).encode("utf-8"),
                6,
            )

    def _next_version_armed(self, html: str) -> int:
        """Advance the wire version AND refresh the recovery baseline in one step.

        This is the canonical primitive for every RENDER-SEND path — any frame
        that ships a freshly-rendered patch/HTML the client applies as new
        display state (and that WRITES ``clientVdomVersion = data.version``,
        ``static/djust/src/02-response-handler.ts:77``). It folds the
        ``_next_version()`` allocation and the ``_arm_recovery(html)`` capture
        into a single call so the two can never drift apart.

        Why this exists (#1817): before #1816 (#1788) several render-send paths —
        the async-result error arms, the deferred-activity render, the hotreload
        frame, the time-travel jumps, and the tick / db_notify broadcasts —
        advanced ``_next_version()`` WITHOUT arming recovery. After such a frame
        the client's applied version was ahead of ``_recovery_version``, so a
        later ``request_html`` returned an ``html_recovery`` stamped with the
        STALE ``_recovery_version`` (``handle_request_html`` uses
        ``self._recovery_version`` for the wire). The client then reset
        ``clientVdomVersion`` backwards (``03-websocket.ts:727``) and the NEXT
        successful diff's ``data.version - 1`` no longer matched — forcing an
        extra recovery round-trip. Routing every render-send path through this
        helper keeps ``_recovery_version == _last_sent_version`` after each
        applied frame, so recovery always resets the client to the version it is
        actually on (#1646 parallel-path discipline: one helper, not N hand-copied
        two-line pairs).

        ``html`` MUST be the full PRE-STRIP HTML returned by
        ``render_with_diff()`` (before ``_strip_comments_and_whitespace`` /
        ``_extract_liveview_content``) — ``handle_request_html`` strips and
        extracts the cached ``_recovery_html`` on demand, so arming with the
        already-stripped/extracted content would double-process it.

        NON-render frames (the mount baseline, ``navigate`` / ``reload`` /
        error-only frames with no new render HTML) must stay on the bare
        ``_next_version()`` — they advance the wire sequence but have no
        client-applied display HTML to recover to.
        """
        version = self._next_version()
        self._arm_recovery(html)
        return version

    @staticmethod
    def _hotreload_broadcast_suppressed(patches: Optional[list]) -> bool:
        """Should this hot-reload broadcast be dropped? (#763, #2215)

        The suppression this answers used to live inside `_send_update`, and
        that was the bug: Python evaluates arguments before the call, so the
        armed `version=self._next_version_armed(html)` kwarg was already spent
        by the time the guard ran, and the version went to a frame that never
        left. Asking HERE — at the one `hotreload=True` call site, before
        allocating — is the whole fix.

        It is the ONLY place the question is asked; the guard inside
        `_send_update` is deliberately gone rather than kept as a backstop, so
        the two cannot drift and there is no second, silent way to fail
        (#1646, #2233). The comment where it used to be explains why that
        direction is the safe one.
        """
        return patches == []

    async def _send_update(
        self,
        patches: Optional[list] = None,
        html: Optional[str] = None,
        version: int = 0,
        cache_request_id: Optional[str] = None,
        reset_form: bool = False,
        timing: Optional[Dict[str, Any]] = None,
        performance: Optional[Dict[str, Any]] = None,
        hotreload: bool = False,
        file_path: Optional[str] = None,
        event_name: Optional[str] = None,
        broadcast: bool = False,
        async_batch: Optional[str] = None,
        source: Optional[str] = None,
        ref: Optional[int] = None,
        parameter_contract_snapshot: Optional[Dict[str, Any]] = None,
        snapshot_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Send a patch or full HTML update to the client.

        Handles both JSON and binary (MessagePack) modes, building the response
        with all optional fields.

        Args:
            patches: VDOM patches to apply (if available, can be empty list)
            html: Full HTML content (fallback when patches is None)
            version: VDOM version for client sync
            cache_request_id: Optional ID for client-side caching (@cache decorator)
            reset_form: Whether to reset form state after update
            timing: Basic timing data for backward compatibility
            performance: Comprehensive performance data
            hotreload: Whether this is a hot reload update
            file_path: File path that triggered hot reload (if hotreload=True)
            event_name: Name of the event that triggered this update (for debug payload)
            async_batch: The token of the background batch this turn started;
                sent with ``async_pending`` (#4309).
            source: Update source tag for client-side event sequencing (#560).
                Values: "tick" (periodic ticks), "broadcast" (server_push),
                "async" (start_async completions), "event" (user-initiated).
                The client buffers tick/broadcast/async patches during pending
                user event round-trips to prevent version interleaving.
            ref: Event reference number echoed back from the client's request,
                allowing the client to match responses to sent events (#560).
            parameter_contract_snapshot: Public contract fields captured with this
                render. Forces a JSON envelope and caches the fields with the
                matching recovery baseline; never rebuild these from current state.
        """
        # #763's empty-patch hot-reload suppression USED TO LIVE HERE, and it is
        # deliberately gone: it now happens at the one `hotreload=True` call
        # site, before the wire version is allocated. See
        # `_hotreload_broadcast_suppressed`.
        #
        # Deliberate, because the two placements fail differently (#2233 — remove
        # the redundant mechanism rather than test around it). Suppressing HERE
        # cannot prevent the caller from having already evaluated
        # `version=...armed(html)` as an argument, so a caller that gets it
        # wrong spends a version on a frame that never ships — a SILENT client
        # version lag costing a recovery round-trip, which is #2215 and took two
        # years to find. With the check only at the call site, a future
        # `hotreload=True` caller that repeats that mistake instead SENDS an
        # empty-patch frame: wasteful, exactly the #763 noise, and loud — the
        # client's version stays consistent and
        # `test_an_idle_connection_receives_no_unsolicited_frames` sees the
        # frame. Trading a silent correctness bug for a visible performance one
        # is the right direction.
        #
        # NON-hot-reload empty patches are still sent, unchanged: user events
        # that legitimately produce no diff still need an acknowledgment so the
        # client can clear loading state.

        # Note: patches=[] (empty list) is valid and should be sent as "patch" type
        # Only patches=None indicates we should send html_update
        if patches is not None:
            response: Dict[str, Any] = {
                "type": "render",
                "patches": patches,
                "version": version,
            }
            # Include HTML if provided (e.g., patch compression fallback)
            if html:
                response["html"] = html
            # #654: gate timing/performance on DEBUG or DJUST_EXPOSE_TIMING so
            # production clients (including unauthenticated cross-origin
            # observers under CSWSH) don't see server-side code-path timings.
            # The browser debug panel is unaffected — it receives timing via
            # _attach_debug_payload which has its own DEBUG gate.
            if _should_expose_timing():
                if timing:
                    response["timing"] = timing
                if performance:
                    response["performance"] = performance
            if reset_form:
                response["reset_form"] = True
            if cache_request_id:
                response["cache_request_id"] = cache_request_id
            if hotreload:
                response["hotreload"] = True
                if file_path:
                    response["file"] = file_path
            if broadcast:
                response["broadcast"] = True
            if async_batch:
                response["async_pending"] = True
                response["async_batch"] = async_batch
            if event_name:
                response["event_name"] = event_name
            if source:
                response["source"] = source
            if ref is not None:
                response["ref"] = ref
            self._attach_debug_payload(response, event_name, performance)
            if parameter_contract_snapshot is not None:
                response.update(parameter_contract_snapshot)
                self._capture_recovery_contracts(response)
            if snapshot_fields:
                # ADR-038: an explicit root's refreshed signed snapshot.
                response.update(snapshot_fields)
            await self._send_render(response)
        else:
            response = {
                "type": "render",
                "html": html,
                "version": version,
            }
            if reset_form:
                response["reset_form"] = True
            if cache_request_id:
                response["cache_request_id"] = cache_request_id
            if async_batch:
                response["async_pending"] = True
                response["async_batch"] = async_batch
            if event_name:
                response["event_name"] = event_name
            if source:
                response["source"] = source
            if ref is not None:
                response["ref"] = ref
            self._attach_debug_payload(response, event_name)
            if parameter_contract_snapshot is not None:
                response.update(parameter_contract_snapshot)
                self._capture_recovery_contracts(response)
            if snapshot_fields:
                # ADR-038: an explicit root's refreshed signed snapshot.
                response.update(snapshot_fields)
            await self._send_render(response)

    async def _dispatch_released_child_event(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Release an event queued on an embedded child's activity (#4179).

        The root's authority is freshly checked first (a revoked one is denied
        and closed 4403, as for a root event); the child's own checks, handler,
        render and ``embedded_update`` are the runtime's child path. A child no
        longer on the page is dropped without an error frame.
        """
        from .runtime import _still_owned

        root = self.view_instance
        runtime = getattr(self, "_runtime", None)
        if root is None or runtime is None or not _still_owned(root, target_view):
            logger.debug(
                "Released activity event for an embedded view no longer on the page dropped"
            )
            return
        if not await self._authorize_released_explicit_event(root):
            return  # root authority revoked: denied and closed 4403, as for a root event
        try:
            await runtime._dispatch_released_child_event(target_view, event_name, params, event_ref)
        finally:
            self._end_explicit_turn(root)

    async def _authorize_released_explicit_event(self, target_view: Any) -> bool:
        """Freshly authorize an explicit view's queued event released here (ADR-038).

        The runtime authorizes an explicit event before its turn, so its own
        activity drain runs already authorized. This consumer drain is reached
        from ``db_notify`` with no authorized turn, so each released event gets
        the runtime's check — ``authorize_event`` on a fresh request against the
        mount binding — and the runtime's fail-closed outcome. Only the mounted
        root carries that binding, so it is only called with the root: children
        are dispatched through the runtime's child path under the root's fresh
        authority (``_dispatch_released_child_event``, #4179).
        """
        if self.view_instance is None:
            # Already denied (or torn down) earlier in this drain.
            return False
        runtime = getattr(self, "_runtime", None)
        binding = getattr(runtime, "_explicit_mount_binding", None)
        try:
            if runtime is None or binding is None or target_view is not runtime.view_instance:
                raise PermissionError("no mount binding for this target")
            from djust._internal.exposure.auth import aauthorize_event

            request = await runtime.transport.explicit_event_request(target_view)
            authorized = await aauthorize_event(target_view, request, binding)
        except Exception:
            # No exception text or traceback: auth providers may include
            # credentials or other internal state in their exceptions.
            revoked = self.view_instance
            if runtime is not None and runtime.view_instance is target_view:
                runtime.view_instance = None
            self.view_instance = None
            await self.send_error(
                "Event authorization failed. Please reload the page.", code="permission_denied"
            )
            await self.close(code=4403)
            await self._release_revoked_view(revoked)
            return False
        target_view._djust_event_request = authorized
        return True

    async def _authorize_explicit_consumer_turn(self, view: Any) -> bool:
        """Fresh authority for a server-originated turn on a root.

        Tick, server_push, db_notify and NOTIFY-drained background work carry
        no inbound event request. Like the runtime's background turns (ADR-038
        D-l), each is authorized against a freshly loaded session before the
        application hook runs; :meth:`_render_background` then commits declared
        state before the frame. A revoked turn gets the foreground denial.
        The caller pops the stashed request with :meth:`_end_explicit_turn`
        when the turn ends.
        """
        runtime = getattr(self, "_runtime", None)
        try:
            if runtime is None:
                raise PermissionError("no runtime owns this view")
            await runtime.authorize_explicit_turn(view)
            return True
        except Exception:  # noqa: BLE001 — auth providers may carry credentials
            await self._deny_explicit_consumer_turn(view)
            return False

    async def _deny_explicit_consumer_turn(self, view: Any) -> None:
        """The foreground denial for a server-originated explicit turn whose
        fresh authorization failed: drop the view, ``permission_denied``, close
        4403, release it. Shared by the stock turn
        (:meth:`_authorize_explicit_consumer_turn`) and the worker-pool push
        turn, which authorizes inside its hop (#4152)."""
        runtime = getattr(self, "_runtime", None)
        if runtime is not None and runtime.view_instance is view:
            runtime.view_instance = None
        revoked = None
        if self.view_instance is view:
            revoked, self.view_instance = view, None
        await self.send_error(
            "Event authorization failed. Please reload the page.", code="permission_denied"
        )
        await self.close(code=4403)
        await self._release_revoked_view(revoked)

    @staticmethod
    async def _release_revoked_view(view: Any) -> None:
        """Tear down a root whose authority was revoked, once its socket is
        closed (#3250 review L1). The view was dropped from the consumer before
        the close, so the disconnect no longer sees it: without this its
        background work, waiters and live handles outlived the connection."""
        if view is None:
            return
        from djust._internal.transport.child_lifecycle import (
            arelease_root_view,
            fire_view_disconnected,
        )

        try:
            await fire_view_disconnected(view)
        finally:
            await arelease_root_view(view, navigation=False, reason="view_disconnect")

    @staticmethod
    def _end_explicit_turn(view: Any) -> None:
        """Drop a turn's authorized request so no later turn can reuse it."""
        if view is not None:
            view.__dict__.pop("_djust_event_request", None)

    async def _authorize_presence_turn(self, view: Any) -> bool:
        """Authorize a presence frame's delivery, at most once per interval.

        Presence (cursor) frames can be very frequent, so one authorization
        against the stored session covers this view's presence frames for
        ``PRESENCE_AUTH_INTERVAL_S`` seconds; every other server turn is
        authorized each time. A refusal closes the connection like any other
        (:meth:`_deny_explicit_consumer_turn`) and clears the window. Under the
        render lock, because a refusal releases the view.
        """
        last = self._presence_authorized_at
        if (
            last is not None
            and last[0]() is view
            and 0 <= _presence_clock() - last[1] < PRESENCE_AUTH_INTERVAL_S
        ):
            return True
        async with self._render_lock:
            if self.view_instance is not view:
                return False
            try:
                allowed = await self._authorize_explicit_consumer_turn(view)
            finally:
                self._end_explicit_turn(view)
        self._presence_authorized_at = (weakref.ref(view), _presence_clock()) if allowed else None
        return allowed

    async def _dispatch_single_event(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Replay one deferred ``dj_activity`` event as an ``event``/``deferred`` turn.

        ADR-044: the replay runs a handler, so it runs the turn chain. See
        :meth:`_dispatch_single_event_body` for the dispatch itself.
        """
        if target_view is None:
            return
        turn = Turn(
            "event",
            "ws",
            source="deferred",
            view=target_view,
            event=event_name if isinstance(event_name, str) else None,
            params=params if isinstance(params, dict) else None,
            scope=getattr(self, "scope", None),
            session_id=getattr(self, "session_id", None),
            port=self,
            ref=event_ref,
        )
        turn._locked = True  # the flush runs under the render lock
        from .security.error_handling import event_error_ref

        # #4322: a replay's error frames never carry another event's ref.
        with event_error_ref(None):
            await run_turn(
                turn,
                lambda _turn: self._dispatch_single_event_body(
                    target_view, event_name, params, event_ref
                ),
            )

    async def _dispatch_single_event_body(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Dispatch one event released outside a runtime turn (``db_notify``'s drain).

        The dispatch is the runtime's: validation, handler, commit, render and
        frame. What is the consumer's is that no turn authorized this one, so
        each released event is authorized here first (ADR-038).

        The caller already holds ``self._render_lock``, which is not reentrant,
        and has stripped the ``_activity`` marker from ``params``.
        """
        root = self.view_instance
        if target_view is not root:
            # #4179: an event queued on an embedded child's activity goes
            # through the runtime's child path under the root's authority.
            await self._dispatch_released_child_event(target_view, event_name, params, event_ref)
            return
        if not await self._authorize_released_explicit_event(target_view):
            return
        # Authorized only with a runtime that holds this view.
        try:
            await self._runtime._dispatch_single_event_body(
                target_view, event_name, params, event_ref
            )
        finally:
            self._end_explicit_turn(target_view)

    def _attach_debug_payload(
        self,
        response: Dict[str, Any],
        event_name: Optional[str] = None,
        performance: Optional[Dict[str, Any]] = None,
        *,
        fallback_reason: Optional[str] = None,
        patch_bytes: Optional[int] = None,
        render_ms: Optional[float] = None,
    ) -> None:
        """
        Attach slim _debug payload to a WebSocket response when DEBUG is enabled.

        Only sends variables (which change per event), performance, turn_timing,
        and patches. Handler metadata is static and only sent on initial mount via
        get_debug_info() / window.DJUST_DEBUG_INFO.
        """
        from .config import debug_panel_enabled

        # DEBUG and ``debug_panel`` (on by default) — no panel, no payload.
        if not debug_panel_enabled():
            return

        if not self.view_instance:
            return

        try:
            from .observability.tracing import build_debug_turn_timing

            debug_info = self.view_instance.get_debug_update()
            if event_name:
                debug_info["_eventName"] = event_name
            if performance:
                debug_info["performance"] = performance
            if "patches" in response:
                debug_info["patches"] = response["patches"]
            debug_info["turn_timing"] = build_debug_turn_timing(
                self.view_instance,
                response,
                event_name=event_name,
                transport="ws",
                fallback_reason=fallback_reason,
                patch_bytes=patch_bytes,
                state_sizes=debug_info.get("state_sizes"),
                render_ms_fallback=render_ms,
            )
            response["_debug"] = debug_info
        except Exception as e:
            logger.debug("Failed to attach debug payload: %s", e)

    def _get_client_ip(self) -> Optional[str]:
        """Extract the trustworthy client IP from the ASGI scope.

        Defaults to the real socket peer; ``X-Forwarded-For`` is honored only
        when ``DJUST_TRUSTED_PROXY_COUNT`` is set (peeled from the right). See
        :func:`djust._internal.transport.client_ip.resolve_client_ip` — this keeps a client from
        spoofing XFF to bypass per-IP rate limiting or poison a cooldown.
        """
        from djust._internal.transport.client_ip import resolve_client_ip

        headers = dict(self.scope.get("headers", []))
        forwarded = headers.get(b"x-forwarded-for")
        fwd = forwarded.decode("utf-8") if forwarded else None
        client = self.scope.get("client")
        peer = client[0] if client else None
        return resolve_client_ip(fwd, peer)

    async def _refuse_outdated_client(self, data: Dict[str, Any]) -> None:
        """Make an outdated client reload: a ``reload`` frame, then close 4409 (#3658).

        Past ``RELOAD_BREAKER_LIMIT`` refusals of one session within
        ``RELOAD_BREAKER_SECONDS`` it closes with 4409 alone: a cached page
        shell keeps serving the old bundle, and another reload would loop
        (``_protocol.note_refusal``).
        """
        from djust._internal.transport.protocol import anote_refusal, session_key_of

        reload = await anote_refusal(
            session_key_of(self.scope.get("session")), legacy_ws=data.get(PROTOCOL_FIELD) is None
        )
        logger.info(
            "WebSocket %s from a client speaking protocol %s (server speaks %s): %s",
            sanitize_for_log(str(data.get("type"))),
            sanitize_for_log(str(data.get(PROTOCOL_FIELD))),
            PROTOCOL_VERSION,
            "reload" if reload else "closed, no reload (refused again within the breaker window)",
        )
        if reload:
            await self.send_json(reload_frame())
        await self.close(code=PROTOCOL_CLOSE_CODE)

    def _log_per_ip_refusal(self, client_ip: str, max_per_ip: int) -> None:
        """Log why the per-IP limit refused this socket (close code 4429)."""
        from djust._internal.transport.client_ip import _trusted_proxy_count

        if ip_tracker.in_cooldown(client_ip):
            reason = (
                "the address is in its reconnect cooldown after a rate-limit "
                "disconnect (DJUST_CONFIG['rate_limit']['reconnect_cooldown'])"
            )
        else:
            reason = (
                "the address already has %d open WebSockets on this process "
                "(DJUST_CONFIG['rate_limit']['max_connections_per_ip'])" % max_per_ip
            )
        headers = dict(self.scope.get("headers", []))
        proxy_note = ""
        if headers.get(b"x-forwarded-for") and _trusted_proxy_count() == 0:
            proxy_note = (
                ". The request carries X-Forwarded-For but DJUST_TRUSTED_PROXY_COUNT "
                "is 0, so every client behind the proxy counts as this one address; "
                "set DJUST_TRUSTED_PROXY_COUNT to the number of proxies in front of the app"
            )
        logger.warning(
            "WebSocket from %s refused with close code 4429: %s%s",
            client_ip,
            reason,
            proxy_note,
        )

    async def connect(self) -> None:
        """Handle WebSocket connection"""
        # Per-connection default: the socket is open until a close()/disconnect()
        # (or a send-after-close rejection) flips this. _send_frame still reads it
        # via getattr() so a directly-instantiated consumer (unit tests) is safe
        # before connect() runs.
        self._ws_close_sent = False

        # CSWSH defense (#653): reject the handshake *before* self.accept()
        # unless its Origin is this server's own origin (scheme, host, port)
        # or a trusted one (djust.security.origin). Defense in depth on top of
        # DjustMiddlewareStack's validator — the consumer-level check still
        # protects apps that route directly to LiveViewConsumer.
        from .security.origin import websocket_origin_rejection

        rejection = websocket_origin_rejection(self.scope)
        if rejection is not None:
            logger.warning(
                "WebSocket connection rejected: %s",
                sanitize_for_log(rejection),
            )
            await self.close(code=4403)
            return

        if await legacy_ws_cooldown(self.scope):
            await self.close(code=PROTOCOL_CLOSE_CODE)
            return

        await self.accept()

        from ._clock_loops import register_serving_loop

        register_serving_loop()

        # Generate session ID
        import uuid

        self.session_id = str(uuid.uuid4())

        # Per-IP connection limit and cooldown check
        client_ip = self._get_client_ip()
        rl_cfg = djust_config.get("rate_limit", {})
        if not isinstance(rl_cfg, dict):
            rl_cfg = {}
        if client_ip:
            max_per_ip = rl_cfg.get("max_connections_per_ip", 10)
            if not ip_tracker.connect(client_ip, max_per_ip):
                self._log_per_ip_refusal(client_ip, max_per_ip)
                await self.close(code=4429)
                return
        # Set once the slot is held: disconnect() gives back the slot of this address.
        self._client_ip = client_ip

        # Add to hot reload broadcast group
        await self.channel_layer.group_add("djust_hotreload", self.channel_name)

        # Initialize per-connection rate limiter
        self._rate_limiter = ConnectionRateLimiter(
            rate=rl_cfg.get("rate", 100),
            burst=rl_cfg.get("burst", 20),
            max_warnings=rl_cfg.get("max_warnings", 3),
            upload_rate=rl_cfg.get("upload_rate", 200),
            upload_burst=rl_cfg.get("upload_burst", 400),
        )

        # Send connection acknowledgment
        await self.send_json(
            {
                "type": "connect",
                "session_id": self.session_id,
                PROTOCOL_FIELD: PROTOCOL_VERSION,
                # The client refuses to send a frame over this (0 = no limit).
                "max_message_size": djust_config.get("max_message_size", 65536),
                # The client keeps its upload frames within these.
                "upload_rate": rl_cfg.get("upload_rate", 200),
                "upload_burst": rl_cfg.get("upload_burst", 400),
            }
        )

    async def disconnect(self, close_code: int) -> None:
        """Handle WebSocket disconnection"""
        from djust._internal.transport.child_lifecycle import (
            discard_sticky_child,
            arelease_root_view,
            fire_view_disconnected,
        )

        self._disconnect_entered = True
        # The socket is gone — any frame a handler still tries to send from
        # here on would be rejected by the ASGI server (_send_frame drops it).
        self._ws_close_sent = True
        # Frames still waiting in the outbound buffer have nobody to reach.
        self._abandon_outbound()
        # Pushes deferred while the session was busy have nobody to reach
        # (#3001). First, so a later cleanup step that raises can't leave the
        # drain running.
        self._cancel_deferred_pushes()
        # A turn running on a view's lane finishes before its view is released,
        # as it did when frames ran one at a time in the receive loop; turns
        # still queued are dropped (#3252).
        lanes = self._lanes()
        for lane in lanes:
            lane.drop_queued()
        self._pending_uploads = {}
        self._aborted_uploads = {}
        for lane in lanes:
            await lane.quiesce()
        # A deferred save (``_save_policy``) writes what the views' last turns
        # changed, before ``disconnected()`` and the release: a clean close or
        # a graceful shutdown that closes the socket loses nothing.
        await _flush_states_of([self, *(slot.facade for slot in self._slot_map().values())])

        # Clear the tenant ContextVar bound at mount (Finding #6) so the
        # consumer task doesn't carry a stale tenant if the executor/context is
        # reused. No-op when tenants is unavailable.
        _bind_tenant(None)

        # Release observability registry entry first — it's weakly-held
        # anyway but explicit cleanup avoids a brief stale entry window.
        self._forget_observed_view(self)

        # Release IP connection slot
        client_ip = getattr(self, "_client_ip", None)
        if client_ip:
            ip_tracker.disconnect(client_ip)

        # Remove from hot reload broadcast group
        await self._discard_group("djust_hotreload")

        # Every view on the socket is torn down: the page view, then each view
        # mounted beside it (#3252). ``consumers`` holds the page view's
        # consumer (this one) and the stand-in of each slot, which read and
        # write their own view's state through the same attribute names.
        slots = list(self._slot_map().values())
        self._slot_map().clear()
        for slot in slots:
            slot.closing = True
        consumers: List[Any] = [self, *(slot.facade for slot in slots)]
        mounted_views = [c.view_instance for c in consumers if c.view_instance is not None]
        for slot in slots:
            self._forget_observed_view(slot.facade)

        for consumer in consumers:
            await self._leave_view_groups(consumer)

        # Clean up presence tracking for every mounted view (#3250 review M3:
        # the views mounted beside the page view too, not only view_instance)
        await self._untrack_presence_of([*self._take_deferred_presence_untrack(), *mounted_views])

        for consumer in consumers:
            # Cancel tick task and wait for it to finish
            if consumer._tick_task:
                consumer._tick_task.cancel()
                try:
                    await consumer._tick_task
                except asyncio.CancelledError:
                    pass  # Expected when cancelling a running tick task during disconnect
                consumer._tick_task = None

        # Tear each mounted view down (#3244): each root is disposed with its
        # whole subtree, including async work, and its Rust live handles are
        # dropped.
        for view in mounted_views:
            # The view's ``disconnected()`` hook (#3007), before its release;
            # a cancellation during the hook still releases the view.
            try:
                await fire_view_disconnected(view)
            finally:
                await arelease_root_view(view, navigation=False, reason="view_disconnect")

        # Sticky LiveViews (Phase C Fix F2): drain any sticky children that
        # were staged on the consumer during a live_redirect but for which
        # ``_mount_page`` has not yet completed. Without this, a WS
        # disconnect mid-redirect (rare but reachable) leaves the preserved
        # sticky instances alive with their background tasks still running
        # on a "zombie" consumer whose view is gone.
        if self._sticky_preserved:
            for child in list(self._sticky_preserved.values()):
                discard_sticky_child(child)
            self._sticky_preserved = {}

        # Clean up session state (the live handles went with the views above)
        for consumer in consumers:
            consumer.view_instance = None
            # (#1919, Finding A) Also null the shared runtime's view so a later
            # re-mount on a reused consumer/runtime is never silently no-op'd by
            # ``dispatch_mount``'s ``if view_instance is not None`` idempotency guard.
            runtime = getattr(consumer, "_runtime", None)
            if runtime is not None:
                runtime.view_instance = None

    @owned_diagnostic_scope
    async def receive(
        self, text_data: Optional[str] = None, bytes_data: Optional[bytes] = None
    ) -> None:
        """Handle incoming WebSocket messages.

        One protected diagnostic scope per message (ADR-038 D-a): the
        catch-all below also receives failures from the verbs that bypass
        ``dispatch_message`` (``request_html``, ``live_redirect_mount``,
        ``mount_batch``, uploads, presence, ...), and
        ``handle_exception`` is value-free there unless the owner allows details.
        """
        logger.debug(
            "[WebSocket] receive called: text_data=%s, bytes_data=%s",
            text_data[:100] if text_data else None,
            bytes_data is not None,
        )

        try:
            # Check message size
            max_msg_size = djust_config.get("max_message_size", 65536)
            if bytes_data:
                raw_size = len(bytes_data)
            elif text_data:
                char_len = len(text_data)
                # Only skip encode when even worst-case (4 bytes/char) is under limit
                raw_size = (
                    char_len if char_len * 4 <= max_msg_size else len(text_data.encode("utf-8"))
                )
            else:
                raw_size = 0
            if max_msg_size and raw_size > max_msg_size:
                if await self._message_over_limit("unknown", {}):
                    return
                logger.warning("Message too large (%d bytes, max %d)", raw_size, max_msg_size)
                await self.send_error(
                    # The "Message too large (N bytes)" prefix is parsed by
                    # clients (signature-pad.js); keep it.
                    f"Message too large ({raw_size} bytes); the server's max_message_size "
                    f"is {max_msg_size}. Send files with UploadMixin, or raise "
                    "DJUST_CONFIG['max_message_size'].",
                    code="message_too_large",
                    limit=max_msg_size,
                )
                return

            # Check for binary upload frames
            if bytes_data and len(bytes_data) >= 17:
                # Check if this looks like an upload frame (first byte is 0x01-0x03)
                frame_type = bytes_data[0]
                if frame_type in (0x01, 0x02, 0x03):
                    # Rate-account upload frames BEFORE dispatch (#F17). The
                    # global gate below "applies to ALL message types (#107)",
                    # but binary upload frames used to early-return here without
                    # passing it — leaving the highest-volume message class
                    # unthrottled and never tripping the abuse-disconnect. Use a
                    # dedicated higher-ceiling upload bucket so legitimate
                    # high-volume uploads aren't throttled, while a flood still
                    # depletes the bucket → should_disconnect() → close(4429).
                    # The rest of an upload the limit already stopped is not a
                    # flood: a client sends it before it hears of the stop.
                    if self._is_rest_of_stopped_upload(bytes_data):
                        return
                    if not self._rate_limiter.check_upload():
                        if self._rate_limiter.should_disconnect():
                            logger.warning("Upload-frame rate limit exceeded, disconnecting client")
                            client_ip = getattr(self, "_client_ip", None)
                            if client_ip:
                                _rl = djust_config.get("rate_limit", {})
                                cooldown = (
                                    _rl.get("reconnect_cooldown", 5) if isinstance(_rl, dict) else 5
                                )
                                ip_tracker.add_cooldown(client_ip, cooldown)
                            await self.close(code=4429)
                            return
                        # An upload with a frame missing is lost: say so.
                        if await self._stop_rate_limited_upload(bytes_data):
                            return
                        await self.send_json(
                            {
                                "type": "rate_limit_exceeded",
                                "message": "Too many upload frames, some are being dropped",
                            }
                        )
                        return
                    await self._handle_upload_frame(bytes_data)
                    return

            # Decode message
            try:
                if bytes_data:
                    data = msgpack.unpackb(bytes_data, raw=False)
                else:
                    # text_data is Optional[str] per the Channels signature; in the
                    # no-binary branch a real frame always carries text. A None here
                    # raises TypeError, caught by the surrounding handler.
                    data = json.loads(text_data)  # type: ignore[arg-type]
            except Exception:
                # A frame that does not decode costs a message like any other.
                if await self._message_over_limit("unknown", {}):
                    return
                raise
            if not isinstance(data, dict):
                if not await self._message_over_limit("unknown", {}):
                    await self.send_error("Invalid message format")
                return

            msg_type = data.get("type")

            # Global rate limit check — applies to ALL message types (#107)
            if await self._message_over_limit(msg_type or "unknown", data):
                return

            # ---- Frame routing (#1852) -------------------------------------
            # Runtime-owned verbs are routed through the SINGLE
            # ``ViewRuntime.dispatch_message`` chokepoint (runtime.py:246) so a
            # future security/policy control added there auto-applies to the WS
            # transport (the SSE transport already routes every inbound frame
            # through ``dispatch_message``). Everything else is an explicit,
            # documented WS-only extension set delegated to bespoke consumer
            # handlers.
            #
            # ROUTED via dispatch_message (RUNTIME_OWNED_VERBS):
            #   * url_change  — wire-blind, fully shared with SSE since #1237.
            #   * event       — flipped onto the runtime in ADR-022 Iter 2 Phase
            #     2.3b (#1907, THE FLIP). Phase 2.3a grew ``dispatch_event`` into a
            #     functional SUPERSET of the (now deleted) bespoke
            #     ``_handle_event_inner``: the ``event_context`` render-lock +
            #     #1677 origin + PerformanceTracker/SQL observability,
            #     ``view_id`` sticky-child + ``component_id`` LiveComponent
            #     routing, ``dj_activity`` gate + flush,
            #     #1466 session state-save + ADR-018 sticky-child save, #1777
            #     reauth, #700 identity push-only auto-skip, patch compression,
            #     ``_force_full_html`` + ``embedded_update`` framing, the #1788/
            #     #1858 consumer-owned wire version + recovery arming (via the
            #     ``next_client_version`` hook), and the per-render observability
            #     (DJE-053 warning + ``record_handler_timing`` +
            #     ``_emit_full_html_update`` signal, via the ``on_render_emitted``
            #     / ``on_handler_timing`` hooks). One event path, not two (#1646).
            #
            #   * mount       — flipped onto the runtime in ADR-022 Iter 3 Phase
            #     3.3b (#1919, THE MOUNT FLIP). Phases 3.0-3.3a grew
            #     ``dispatch_mount`` into a functional SUPERSET of the (now
            #     deleted) bespoke ``_mount_page`` body: the F22 view resolver,
            #     pre-mount auth+tenant sequence (``run_pre_mount_auth`` via
            #     ``_check_auth``), ``on_mount`` hooks, session/signed-snapshot
            #     state restore (#1466/#1552), post-mount object-permission
            #     (ADR-017), ``handle_params``, the no-arm mount
            #     wire version (``next_mount_version``, Finding C), the sticky_hold
            #     pre-mount frame (``on_mount_render_ready``, Finding B residual),
            #     the auth verdict→close finalize (``finalize_mount_auth``, Finding
            #     E), the WS post-mount channel-layer wiring + tick + flags
            #     (``on_view_mounted``, Finding B residual), and the 2-queue
            #     mount-time drain. One mount path, not two — the #1646 mount
            #     convergence COMPLETE.
            #
            # WS-ONLY EXTENSION SET (no runtime equivalent; binary upload
            # frames 0x01/0x02/0x03 are handled above before decode):
            #   mount_batch, ping, live_redirect_mount, upload_register,
            #   upload_resume, request_html. The time-travel and bug-capture
            #   share frames were removed in 2.0 (#4184): an old client that
            #   still sends one gets the unknown-message-type refusal below.
            if msg_type in MOUNT_VERBS and not frame_protocol_ok(data):
                # #3658: an outdated (cached) bundle. Old clients reload on
                # the hot-reload frame; new ones do not reconnect after 4409.
                await self._refuse_outdated_client(data)
                return
            if msg_type in self.RUNTIME_OWNED_VERBS:
                # Runtime-owned: route through the dispatch_message chokepoint
                # rather than calling the bespoke handler directly, so future
                # chokepoint-level controls cover this verb on the WS path. The
                # membership check (not a hardcoded ``== "url_change"``) makes
                # ``RUNTIME_OWNED_VERBS`` LOAD-BEARING (#1852): adding a verb to
                # the set automatically routes it here, and the contract test
                # (``TestRuntimeOwnedVerbsContract``) fails if the set and this
                # arm ever drift. This is the FIRST arm, so ``event`` (#1907) AND
                # ``mount`` (#1919, THE MOUNT FLIP) both land here — NOT the deleted
                # ``elif`` arms that used to call the bespoke event /
                # mount handlers.
                await self._route_runtime_owned(data)
            elif msg_type == "mount_batch":
                await self.handle_mount_batch(data)
            elif msg_type == "unmount":
                await self.handle_unmount(data)
            elif msg_type == "ping":
                # The client pings every 30 s, and the ping is the presence
                # heartbeat (there is no separate heartbeat frame): without
                # it a tracked user expired after PRESENCE_TIMEOUT (60 s) on an
                # open page (#2968). Refreshed before the pong, so the pong
                # means the heartbeat landed. Every mounted view is refreshed,
                # not only the page view (#3252, #3254).
                if any(getattr(v, "_presence_tracked", False) for v in self._mounted_views()):
                    await self.handle_presence_heartbeat(data)
                await self.send_json({"type": "pong"})
                from djust._internal.transport.idle_sleep import sleep_if_idle

                for consumer in self._view_consumers():
                    await sleep_if_idle(consumer.view_instance, consumer._render_lock)
            elif msg_type == "live_redirect_mount":
                await self.handle_live_redirect_mount(data)
            elif msg_type == "upload_register":
                await self._route_to_view(data, "_handle_upload_register")
            elif msg_type == "upload_resume":
                await self._route_to_view(data, "_handle_upload_resume")
            elif msg_type == "request_html":
                await self._route_to_view(data, "handle_request_html")
            else:
                logger.warning("Unknown message type: %s", msg_type)
                await self.send_error(f"Unknown message type: {msg_type}")

        except json.JSONDecodeError as e:
            error_msg = f"Invalid JSON in WebSocket message: {str(e)}"
            logger.error(error_msg)
            await self.send_error(_safe_error(error_msg, "Invalid message format"))
        except Exception as e:
            # Handle exception: logs (with stack trace only in DEBUG) and returns safe response
            response = handle_exception(
                e,
                error_type="default",
                logger=logger,
                log_message="Error in WebSocket receive",
            )
            await self.send_json(response)
        finally:
            # A mount frame replaced the views mounted before it: now that the
            # replacement has mounted (or failed to), their presence goes (#3254).
            await self._flush_deferred_presence_untrack()

    async def _refuse_unmounted_target(self, data: Dict[str, Any]) -> None:
        """Answer a frame addressed to a view that is not mounted (#3252).

        The frame is not run on any other view. An ``event`` keeps its ``ref``
        so the client can settle the request it sent.
        """
        fields: Dict[str, Any] = {}
        ref = data.get("ref")
        if type(ref) is int or type(ref) is float:
            try:
                fields["ref"] = int(ref)
            except (ValueError, OverflowError):
                # A forged NaN/infinity ref is not echoed; the refusal still goes out.
                pass
        # ``view_unavailable``, as the SSE transport answers (additive).
        await self.send_error(
            "View not mounted. Please reload the page.", code="view_unavailable", **fields
        )

    async def _route_runtime_owned(self, data: Dict[str, Any]) -> None:
        """Send a runtime-owned frame (``mount``, ``event``, ``url_change``) to its view.

        A ``mount`` without a ``target_id`` mounts the page view, replacing
        the views mounted before it. One with a ``target_id`` adds a view
        beside them (#3252). ``event`` and ``url_change`` run on the view their
        ``target_id`` names; without one, on the page view.
        """
        if data.get("type") == "mount":
            if data.get("target_id") is not None:
                await self._mount_slot(data)
            else:
                await self._dispatch_runtime_owned(data)
            return
        consumer = self._route_consumer(data)
        if consumer is None:
            await self._refuse_unmounted_target(data)
            return
        queued = self._queue_on_lane(consumer, "", data)
        if queued is None:
            await self._refuse_busy_view(data)
            return
        if queued:
            return
        await consumer._dispatch_runtime_owned(data)

    async def _route_to_view(self, data: Dict[str, Any], handler: str) -> None:
        """Run the consumer handler ``handler`` for the view ``data`` addresses."""
        consumer = self._route_consumer(data)
        if consumer is None:
            await self._refuse_unmounted_target(data)
            return
        if handler in ("_handle_upload_register", "_handle_upload_resume"):
            self._note_upload_owner(data.get("ref"), consumer)
        queued = self._queue_on_lane(consumer, handler, data)
        if queued is None:
            stopped = self._finish_queued_upload(handler, data, consumer)
            await self._refuse_busy_view(data)
            await self._fail_stopped_upload(consumer, stopped)
            return
        if queued:
            return
        stopped = None
        try:
            await getattr(consumer, handler)(data)
        finally:
            stopped = self._finish_queued_upload(handler, data, consumer)
        await self._fail_stopped_upload(consumer, stopped)

    #: Uploads whose ``upload_register`` / ``upload_resume`` is queued on a view's
    #: lane remembered at most this many at a time (#3252).
    _MAX_PENDING_UPLOADS = 256

    def _note_upload_owner(self, ref: Any, consumer: Any) -> None:
        """Remember which view an upload ref was registered for, before it has run.

        The upload's binary frames carry only the ref. A register that is still
        queued on its view's lane has not put the ref in that view's manager, so
        without this the chunks that follow it would be routed to the wrong view
        and lost.
        """
        if not isinstance(ref, str) or not ref:
            return
        pending: Dict[str, Any] = getattr(self, "_pending_uploads", None) or {}
        self._pending_uploads = pending
        pending.pop(ref, None)
        pending[ref] = consumer
        while len(pending) > self._MAX_PENDING_UPLOADS:
            pending.pop(next(iter(pending)))

    def _finish_queued_upload(self, handler: str, data: Dict[str, Any], consumer: Any) -> Any:
        """An ``upload_register`` / ``upload_resume`` has run (or was refused): its
        ref no longer needs the pending map, and an upload that was stopped while
        its register waited is cancelled now that its entry exists.

        Returns the entry so cancelled when it was still live (its view's
        ``handle_upload_failed`` is due, #4312; see :meth:`_fail_stopped_upload`),
        else None.
        """
        if handler not in ("_handle_upload_register", "_handle_upload_resume"):
            return None
        ref = data.get("ref")
        if not isinstance(ref, str):
            return None
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        if ref in (getattr(self, "_aborted_uploads", None) or {}):
            manager = getattr(getattr(consumer, "view_instance", None), "_upload_manager", None)
            if manager is not None:
                entry = _live_upload_entry(manager, ref)
                manager.cancel_upload(ref)
                return entry
        return None

    async def _fail_stopped_upload(self, consumer: Any, entry: Any) -> None:
        """Tell the view an upload the server stopped has failed (#4312).

        The browser was told ``error`` (:meth:`_abort_upload`); the view hears
        ``handle_upload_failed(name, entry, "error")``. Nothing for ``None``.
        """
        if entry is None:
            return
        manager = getattr(getattr(consumer, "view_instance", None), "_upload_manager", None)
        if manager is not None:
            await consumer._run_upload_hook(manager, _UPLOAD_FAILED, entry, "error")

    def _forget_upload(self, ref: Any) -> None:
        """An upload ended (complete, cancel, error): drop what is remembered of it."""
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        (getattr(self, "_aborted_uploads", None) or {}).pop(ref, None)

    def _forget_uploads_of(self, consumer: Any) -> None:
        """A view is released: nothing remembered for it outlives it."""
        pending = getattr(self, "_pending_uploads", None) or {}
        for ref in [r for r, owner in pending.items() if owner is consumer]:
            pending.pop(ref, None)
        aborted = getattr(self, "_aborted_uploads", None) or {}
        for ref in [r for r, owner in aborted.items() if owner is consumer]:
            aborted.pop(ref, None)

    def _upload_queue_budget(self) -> int:
        """Bytes of upload frames a busy view's lane may hold (#3252).

        ``rate_limit.upload_burst`` frames (default 400) of ``max_message_size``
        (default 64 KiB), about 25 MiB: what the connection's upload rate limit
        lets a client send in one burst, so an ordinary upload of a default-sized
        file (10 MB, 160 chunks of 63 KiB) fits behind a busy view many times over.
        """
        size = djust_config.get("max_message_size", 65536)
        size = size if type(size) is int and size > 0 else 65536
        return self._upload_burst() * size

    def _lanes(self) -> List["ViewLane"]:
        """The lane of the page view and of each view beside it that has one."""
        owners = [self, *(slot.facade for slot in list(self._slot_map().values()))]
        lanes = [getattr(owner, "_lane", None) for owner in owners]
        return [lane for lane in lanes if lane is not None]

    def _cancel_lanes(self) -> None:
        for lane in self._lanes():
            lane.cancel()

    async def _refuse_busy_view(self, data: Dict[str, Any]) -> None:
        """Answer a frame for a view that already has as many turns waiting as it may."""
        fields: Dict[str, Any] = {"code": "view_busy", **_echoed_ref(data)}
        if isinstance(data.get("target_id"), str):
            fields["target_id"] = data["target_id"]
        # Which event was dropped, so the application can decide to send it
        # again: the frame is refused, not queued, and the client does not retry.
        if isinstance(data.get("event"), str):
            fields["event"] = data["event"][:100]
        await self.send_error("This view is busy. Try again in a moment.", **fields)

    def _queue_on_lane(self, consumer: Any, handler: str, data: Dict[str, Any]) -> Optional[bool]:
        """Queue a frame on its view's lane instead of running it here (#3252).

        True when queued; None when the view's lane is full (the caller refuses
        the frame); False when the frame is to run inline. A socket that hosts several views runs each view's
        frames on a lane of its own, one at a time and in order, so a slow
        handler in one view does not hold up the frames of the others. A socket
        with one view, and no turns left on its lane, runs the frame inline in
        the receive loop exactly as before.
        """
        lane = getattr(consumer, "_lane", None)
        if lane is None:
            if not self._slot_map():
                return False
            lane = consumer._lane = ViewLane()
        elif not self._slot_map() and not lane.busy():
            return False
        return True if lane.submit(consumer._run_lane_item, (handler, data)) else None

    @owned_diagnostic_scope
    async def _run_lane_item(self, item: Tuple[str, Dict[str, Any]]) -> None:
        """Run one queued frame for the view ``self`` runs, as ``receive`` would.

        ``handler`` is the consumer method of a view-addressed verb, or empty
        for a runtime-owned one (``event``, ``url_change``). A failure answers
        with the same protected error ``receive`` sends.
        """
        handler, data = item
        try:
            if handler:
                stopped = None
                try:
                    await getattr(self, handler)(data)
                finally:
                    stopped = _real_consumer(self)._finish_queued_upload(handler, data, self)
                await _real_consumer(self)._fail_stopped_upload(self, stopped)
            else:
                await self._dispatch_runtime_owned(data)
        except Exception as e:
            response = handle_exception(
                e,
                error_type="default",
                logger=logger,
                log_message="Error in WebSocket receive",
            )
            await self.send_json(response)

    async def _mount_page(
        self,
        data: Dict[str, Any],
        sticky_preserved: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Mount a view on this consumer through :class:`ViewRuntime`.

        ``receive()`` routes a ``mount`` frame through
        :meth:`_dispatch_runtime_owned` -> ``dispatch_message`` ->
        ``dispatch_mount``; this is the entry point of the two WS-only callers that
        pass the extra keyword arguments: :meth:`handle_live_redirect_mount` (its
        ``sticky_preserved`` makes the ``sticky_hold`` frame precede the mount frame)
        and :meth:`_mount_one` (the ``mount_batch`` collector). It releases the old
        view, runs the mount, and reads the mounted view back.

        Three flip findings (ADR-022 Iter 3) handled here / by the runtime:

        * **(A) Idempotency reset** — ``dispatch_mount`` early-returns when
          ``runtime.view_instance is not None`` (the legacy GET-mount double-fire
          guard). The consumer nulls ``self.view_instance`` on disconnect /
          auth-fail / ``live_redirect`` teardown but NEVER ``runtime.view_instance``,
          so a re-mount on a runtime that already mounted once would silently
          no-op (the #560-class landmine). We null ``runtime.view_instance`` BEFORE
          dispatching so every (re-)mount actually runs.
        * **(B) Ownership inverts** — ``url_change`` / ``event`` mirror
          consumer→runtime; ``mount`` CREATES the view (runtime→consumer), so we
          read back ``self.view_instance = runtime.view_instance`` after dispatch.
          The WS post-mount consumer attrs (``_view_group`` / ``_tick_task`` /
          presence + db_notify groups / ``_sticky_preserved``)
          are written onto the consumer by the ``on_view_mounted`` /
          ``on_mount_render_ready`` transport hooks during the runtime mount.
        * **(C) Mount wire version** — the ``next_mount_version`` hook stamps the
          consumer-owned monotonic ``_next_version()`` WITHOUT arming request_html
          recovery (mount establishes the baseline; it has no prior frame to
          recover to).
        """
        # A page mount on a socket that already has views replaces them
        # (#3245): tear them down first. A view mounted with a ``target_id``
        # (lazy hydration, a ``mount_batch`` entry) is a slot beside the others
        # and never comes through here (#3252).
        await self._release_before_mount()
        runtime = self._get_runtime()
        # (A) Null the runtime's view BEFORE dispatch so a reconnect / live_redirect
        # re-mount is never silently no-op'd by the idempotency early-return.
        runtime.view_instance = None

        # Thread the WS-only direct-caller kwargs into the shape dispatch_mount +
        # its hooks read:
        #   * ``sticky_preserved`` — the ``on_mount_render_ready`` hook reads
        #     ``consumer._sticky_preserved`` (set by handle_live_redirect_mount
        #     already; set it here too for any direct caller passing the kwarg).
        #   * ``state_snapshot`` — ``dispatch_mount`` reads ``data.get("state_snapshot")``
        #     (handle_live_redirect_mount already puts it in ``data``; thread the
        #     kwarg in for direct callers without mutating the caller's dict).
        if sticky_preserved is not None:
            self._sticky_preserved = sticky_preserved
        if state_snapshot is not None and data.get("state_snapshot") is None:
            data = {**data, "state_snapshot": state_snapshot}

        await runtime.dispatch_mount(data)

        # (B) Mount creates the view on the runtime — read it back onto the consumer
        # so disconnect cleanup, request_html recovery, upload/presence handlers,
        # and the batch collector all see the freshly-mounted view (or ``None`` on
        # an auth/hook block, which dispatch_mount cleared on the runtime).
        self.view_instance = runtime.view_instance

    async def _mount_one(
        self, data_view: Dict[str, Any]
    ) -> tuple[bool, Dict[str, Any], Optional[str], Optional[Dict[str, Any]], List[Any]]:
        """Mount + render a single view and return a payload WITHOUT sending.

        Collector seam for :meth:`handle_mount_batch`. Delegates to
        ``_mount_page`` but replaces ``send_json`` on this consumer with
        a capture list so no frames actually flow to the client. The
        caller aggregates captured frames into a single ``mount_batch``
        frame.

        Returns a ``(success: bool, payload: dict, error: Optional[str],
        navigate_frame: Optional[dict], push_events: list)`` tuple:

        - ``success=True`` and ``payload`` is the captured ``mount`` frame
          merged with the caller-supplied ``target_id``.
        - ``success=False`` and ``error`` is the human-readable error
          message; the caller stashes ``{target_id, view, error}`` in the
          batch frame's ``failed[]`` array.
        - ``navigate_frame`` (Fix #4): when the view's ``on_mount`` hook
          or auth stage redirects, ``_mount_page`` emits a
          ``{"type":"navigate","to":...}`` frame instead of a ``mount``
          frame. The collector preserves it so
          ``handle_mount_batch`` can forward the redirect to the client
          in the batch response — without this, the frame was silently
          dropped and the user was never redirected.
        - ``push_events`` (Fix #1295): ``push_event`` frames captured
          during mount. When ``mount()`` calls ``push_event()``,
          ``_flush_push_events`` fires with ``send_json`` swapped for the
          collector, so push events land in ``captured[]``.  The caller
          flushes them after the batch response so they reach the client.

        Isolation: errors in one view MUST NOT propagate and kill the
        batch (see plan §2.3 "atomicity relaxed").
        """
        target_id = data_view.get("target_id") or ""
        view_path = data_view.get("view") or ""

        # The view is mounted as a slot of the socket (#3252): beside the page
        # view and the batch's other views, none of which it replaces. Its
        # frames are collected instead of sent, so the caller can aggregate
        # them into one ``mount_batch`` reply. An entry that names no (or an
        # unusable) ``target_id`` is not addressable by the client afterwards,
        # but is still mounted, under an id of the server's own.
        captured: list = []
        key = target_id if valid_target_id(target_id) else f"batch-{uuid.uuid4().hex}"
        failed = {"target_id": target_id, "view": view_path}
        slot, refusal = await self._open_slot(key)
        if slot is None:
            return False, failed, refusal or "mount failed", None, []
        slot.capture = captured
        # Auth/hook redirects inside the batch must NOT close() the socket
        # (that would kill the sibling views and the collected navigate[], and
        # reconnect-storm the client): a slot mount never closes it. The
        # redirect's navigate frame is collected into navigate[], so a batched
        # login-required view is reported as a redirect, not a bypass.
        try:
            await self._run_slot_mount(slot, data_view, via_message=False)
        except Exception as exc:  # noqa: BLE001 — isolate per-view failures
            # ADR-038: the failed view may never have become view_instance, so
            # its owner is the class the batch entry names, resolved by the
            # shared allowlist-first resolver. An unresolvable class, or an
            # owner that does not allow details, keeps both the log and
            # failed[] value-free.
            from .security.mount import resolve_view_class

            resolution = resolve_view_class(view_path)
            from djust._internal.exposure.diagnostics import diagnostics_policy_allows

            details_allowed = (
                bool(resolution)
                and diagnostics_policy_allows(resolution.view_class)
                and diagnostics_policy_allows(self.view_instance)
            )
            if details_allowed:
                logger.exception(
                    "mount_batch: _mount_one raised for view %s",
                    sanitize_for_log(view_path),
                )
            else:
                logger.error("Protected view operation failed")
            from django.conf import settings as _settings

            # Fix #12 — do not leak exception text in production. In
            # DEBUG mode an owner that allows details gets a truncated string
            # to help diagnose template / auth errors; any other owner never does.
            safe_err = "mount failed"
            if details_allowed and getattr(_settings, "DEBUG", False):
                safe_err = str(exc)[:200]
            return False, failed, safe_err, None, []
        finally:
            slot.capture = None

        # Extract the successful mount frame; any "error" frame means failure.
        # Fix #4: capture "navigate" frames too — those are emitted when
        # auth or on_mount hooks redirect instead of mounting, and were
        # previously silently dropped.
        # Fix #1295: also capture the push events mount() queued (a ``render``
        # frame's effects since #3658): they are sent with send_json swapped for
        # _collect, so they land in captured[]. Extract them and
        # return them so handle_mount_batch can flush them after the batch
        # response (they'd otherwise be silently dropped).
        mount_frame = None
        error_frame = None
        navigate_frame = None
        refused_frame = None
        push_events: list = []
        for frame in captured:
            ftype = frame.get("type")
            if ftype == "mount":
                mount_frame = frame
            elif ftype == "error":
                error_frame = frame
            elif ftype == "view_refused":
                refused_frame = frame
            elif ftype == "render":
                # #3658: a refused mount's navigate is an effect; the batch
                # reply keeps reporting it in ``navigate[]``. The other effects
                # (push events mount() queued) go out after the reply.
                kept = []
                for effect in frame.get("effects") or []:
                    if effect.get("kind") == "navigate" and navigate_frame is None:
                        navigate_frame = {"type": "navigate", "to": effect.get("to")}
                    else:
                        kept.append(effect)
                if kept:
                    push_events.append({**frame, "effects": kept})

        if refused_frame is not None:
            # Refused (login, permission, ``on_mount`` redirect): reported for
            # this view alone, in ``refused[]``; the client shows it in the
            # view's container and no page navigates (#3252).
            return (
                False,
                {"target_id": target_id, "view": view_path},
                None,
                {**refused_frame, "target_id": target_id, "view": view_path},
                push_events,
            )

        if navigate_frame is not None:
            # Redirect — surface through the batch response so the
            # client dispatcher can navigate. target_id is included so
            # the client can associate the redirect with the originating
            # lazy element.
            nav_payload = dict(navigate_frame)
            nav_payload["target_id"] = target_id
            nav_payload["view"] = view_path
            return (
                False,
                {"target_id": target_id, "view": view_path},
                None,
                nav_payload,
                push_events,
            )

        if error_frame is not None:
            err_msg = error_frame.get("message", "mount failed")
            return False, {"target_id": target_id, "view": view_path}, err_msg, None, push_events

        if mount_frame is None:
            return (
                False,
                {"target_id": target_id, "view": view_path},
                "mount produced no frame",
                None,
                push_events,
            )

        # Inject target_id for client-side per-view DOM targeting.
        mount_frame["target_id"] = target_id
        return True, mount_frame, None, None, push_events

    def _max_slots(self) -> int:
        """How many views may be mounted beside the page view."""
        from djust._internal.transport.view_slots import DEFAULT_MAX_SLOTS

        limit = djust_config.get("max_views_per_connection", DEFAULT_MAX_SLOTS)
        return limit if type(limit) is int and limit > 0 else DEFAULT_MAX_SLOTS

    async def _open_slot(self, target_id: Any) -> Tuple[Optional["ViewSlot"], Optional[str]]:
        """Register an empty slot for a view about to mount (#3252).

        Returns ``(slot, None)``, or ``(None, reason)`` when the address is
        unusable or the socket hosts as many views as it may. A view already
        mounted under ``target_id`` is replaced: the same container hydrating
        again tears its previous view down, and only that one.
        """
        if not valid_target_id(target_id):
            return None, "Invalid mount target"
        slots = self._slot_map()
        previous = slots.get(target_id)
        if previous is not None:
            await self._release_slot(previous, reason="view_replaced", navigation=True)
        elif len(slots) >= self._max_slots():
            logger.warning("Refused a mount: this connection already hosts %d views", len(slots))
            return None, "Too many views on this connection"
        slot = ViewSlot(self, target_id)
        slots[target_id] = slot
        return slot, None

    async def _run_slot_mount(
        self, slot: "ViewSlot", data: Dict[str, Any], *, via_message: bool
    ) -> bool:
        """Mount the view of ``data`` into a slot; returns whether it mounted.

        The slot's own runtime does the mount (view resolution, auth, hooks,
        state restore, render), exactly as the page view's does: the slot is
        another root view. A refused or failed mount leaves no slot behind.
        ``via_message`` routes through the runtime's ``dispatch_message``
        chokepoint (a ``mount`` frame); the ``mount_batch`` collector calls
        ``dispatch_mount`` directly, as it always has.
        """
        runtime = slot.runtime
        # (#1919, Finding A) A mount must never be no-op'd by the idempotency
        # guard of ``dispatch_mount``.
        runtime.view_instance = None
        # A slot mount never closes the socket on an auth refusal: the socket
        # carries other views (``finalize_mount_auth`` reads this flag).
        slot.facade._mounting_in_batch = True
        try:
            if via_message:
                await runtime.dispatch_message({**data, "type": "mount"})
            else:
                await runtime.dispatch_mount(data, turn_source="batch")
        except Exception:
            slot.facade._mounting_in_batch = False
            await self._release_slot(slot, reason="mount_failed")
            raise
        slot.facade._mounting_in_batch = False
        # Mount CREATES the view on the runtime: read it back onto the slot.
        slot.facade.view_instance = runtime.view_instance
        if runtime.view_instance is None:
            # Refused (the verdict frame was sent) or failed: no view, no groups.
            await self._release_slot(slot, reason="mount_failed")
            return False
        return True

    async def _mount_slot(self, data: Dict[str, Any]) -> None:
        """Handle a ``mount`` frame that names a ``target_id`` (#3252).

        The view is added beside the page view and the other slots; none of
        them is torn down. Its ``mount`` reply carries the ``target_id``, and
        so does every later frame of that view.
        """
        slot, refusal = await self._open_slot(data.get("target_id"))
        if slot is None:
            await self.send_error(refusal or "mount failed")
            return
        await self._run_slot_mount(slot, data, via_message=True)

    async def handle_unmount(self, data: Dict[str, Any]) -> None:
        """Tear down one view the client no longer shows (#3252).

        ``{"type": "unmount", "target_id": ...}``. The page view and the other
        slots stay live. Unmounting a view that is not mounted is a no-op, so
        the client may send it for a container whose mount never completed.
        """
        target_id = data.get("target_id")
        if not valid_target_id(target_id):
            await self.send_error("Invalid unmount target")
            return
        slot = self._slot_map().get(target_id)
        if slot is None:
            return
        lane = getattr(slot.facade, "_lane", None)
        if lane is not None and lane.busy() and lane.submit(self._unmount_slot, slot):
            # Turns are queued or running for the view: it goes after them, on
            # its own lane, so the receive loop (and every other view) is not
            # held up waiting for them (#3252).
            return
        await self._release_slot(slot, reason="view_unmounted")

    async def _unmount_slot(self, slot: "ViewSlot") -> None:
        """Release a view from its own lane, once the turns before it have run."""
        if self._slot_map().get(slot.target_id) is slot:
            await self._release_slot(slot, reason="view_unmounted")

    async def _message_over_limit(self, msg_type: Any, data: Dict[str, Any]) -> bool:
        """Charge one message to the connection's rate limit.

        Returns True when the message must be dropped; the client has then been
        told, or the socket closed after repeated abuse.
        """
        if self._rate_limiter.check(msg_type):
            return False
        if self._rate_limiter.should_disconnect():
            logger.warning("Rate limit exceeded, disconnecting client")
            client_ip = getattr(self, "_client_ip", None)
            if client_ip:
                _rl = djust_config.get("rate_limit", {})
                cooldown = _rl.get("reconnect_cooldown", 5) if isinstance(_rl, dict) else 5
                ip_tracker.add_cooldown(client_ip, cooldown)
            await self.close(code=4429)
            return True
        refusal: Dict[str, Any] = {
            "type": "rate_limit_exceeded",
            "message": "Too many messages, some events are being dropped",
        }
        if msg_type == "event":
            # The dropped event's ref settles its pending request on
            # the client (#4309); without it the request never ends.
            refusal.update(_echoed_ref(data))
        await self.send_json(refusal)
        return True

    async def handle_mount_batch(self, data: Dict[str, Any]) -> None:
        """Mount multiple views in one frame and reply with one batch frame.

        Wire format:
        - Inbound: ``{"type":"mount_batch", "views":[{view, params, url,
          target_id, has_prerendered}, ...], "client_timezone"}``.
        - Outbound: ``{"type":"mount_batch", "session_id", "views":[...
          per-view payload with target_id...], "failed":[{target_id,
          view, error}...], "navigate":[{target_id, view, to, ...}...]}``.

        The optional ``navigate`` array (Fix #4) carries redirect
        targets for views whose ``on_mount`` or auth stage returned a
        redirect. The client's ``case 'mount_batch':`` iterates
        ``navigate[]`` and dispatches each.

        Atomicity is relaxed: one view's failure does NOT abort the
        batch — survivors ship, failures are isolated in ``failed[]``.
        """
        views_list = data.get("views", [])
        if not isinstance(views_list, list):
            await self.send_error("mount_batch: 'views' must be a list")
            return

        client_timezone = data.get("client_timezone")

        # The batch's views are mounted beside the views already on the socket
        # (#3252): the page view and any view hydrated earlier stay live, and
        # each entry is a slot of its own (``_mount_one``). An entry whose
        # ``target_id`` names a view that is already mounted replaces that view
        # only.
        successes: list = []
        failures: list = []
        navigates: list = []
        refused: list = []
        all_push_events: list = []
        await self._mount_batch_entries(
            views_list, client_timezone, successes, failures, navigates, all_push_events, refused
        )

        response: Dict[str, Any] = {
            "type": "mount_batch",
            "session_id": self.session_id,
            PROTOCOL_FIELD: PROTOCOL_VERSION,
            "views": successes,
            "failed": failures,
        }
        if navigates:
            response["navigate"] = navigates
        if refused:
            response["refused"] = refused
        await self.send_json(response)

        # Fix #1295: flush push events that were captured during mount.
        # When mount() calls push_event(), the mount's effects frame is sent
        # with send_json swapped for _collect in _mount_one — so push events
        # land in captured[] instead of being sent. We extract them in
        # _mount_one and flush them here after the batch response.
        for frame in all_push_events:
            await self.send_json(frame)

    async def _mount_batch_entries(
        self,
        views_list: List[Any],
        client_timezone: Any,
        successes: list,
        failures: list,
        navigates: list,
        all_push_events: list,
        refused: Optional[list] = None,
    ) -> None:
        """Mount each ``mount_batch`` entry in order, sorting the outcomes.

        A batch is one message, so it may ask for as many views as the
        connection may host, each target once. The other entries fail.
        """
        targets: set = set()
        for position, view_data in enumerate(views_list):
            if position >= self._max_slots():
                logger.warning(
                    "mount_batch: %d entries, only the first %d are mounted",
                    len(views_list),
                    position,
                )
                failures.extend(
                    {
                        "target_id": entry.get("target_id", ""),
                        "view": entry.get("view", ""),
                        "error": "Too many views on this connection",
                    }
                    for entry in views_list[position:]
                    if isinstance(entry, dict)
                )
                break
            if not isinstance(view_data, dict):
                failures.append(
                    {
                        "target_id": "",
                        "view": "",
                        "error": "mount_batch entry is not a dict",
                    }
                )
                continue
            target_id = str(view_data.get("target_id", ""))
            if valid_target_id(target_id) and target_id in targets:
                failures.append(
                    {
                        "target_id": target_id,
                        "view": view_data.get("view", ""),
                        "error": "mount_batch names this target twice",
                    }
                )
                continue
            targets.add(target_id)
            # Propagate shared client_timezone if not per-view.
            if client_timezone and "client_timezone" not in view_data:
                view_data = dict(view_data)
                view_data["client_timezone"] = client_timezone
            ok, payload, err, nav, push_events = await self._mount_one(view_data)
            if push_events:
                all_push_events.extend(push_events)
            if ok:
                successes.append(payload)
                continue
            if nav is not None:
                if nav.get("type") == "view_refused" and refused is not None:
                    refused.append(nav)
                else:
                    navigates.append(nav)
                continue
            failed = dict(payload)
            failed["error"] = err or "unknown"
            failures.append(failed)

    # ========================================================================
    # Embedded LiveView Rendering
    # ========================================================================

    def _render_embedded_child(self, child_view: Any) -> str:
        """
        Render an embedded child view's template and return the inner HTML.

        This re-renders just the child's template using Django's template engine,
        without going through the parent's VDOM at all.

        Thin shim over the module-level :func:`render_embedded_child_html` so the
        WS consumer and :class:`~djust.runtime.ViewRuntime` (ADR-022 Iter 2
        Phase 2.1) render embedded children through ONE implementation — the
        #1646 cure for the embedded-render subsystem. The pure (transport-blind)
        render core, including the security-hardened error path, lives in that
        function so there is no parallel copy to drift.
        """
        return render_embedded_child_html(child_view)

    #: Seconds before a deadline turn the view's full lane refused is tried again.
    _UPLOAD_DEADLINE_RETRY_S = 1.0

    async def close(self, code: Optional[int] = None, reason: Optional[str] = None) -> None:
        """Close the socket and remember it, so later sends are dropped.

        Frames the client queued before our close frame reaches it (e.g. the
        ``mount`` sent immediately after the handshake, when connect() rejects
        with 4403/4429) still get dispatched by Channels; ``_send_frame``
        consults this flag to drop their responses instead of hitting the
        transport, which uvicorn would reject with a RuntimeError.
        """
        self._ws_close_sent = True
        buffer = getattr(self, "_outbound", None)
        if buffer is not None:
            # Frames sent before the close still go first (#3658); a client
            # too slow to take them within the grace period loses them.
            await buffer.flush(_CLOSE_FLUSH_TIMEOUT_S)
        try:
            if reason is None:
                # channels<4.1 close() has no reason parameter.
                await super().close(code)
            else:
                await super().close(code, reason)
        except OSError as exc:
            # The peer closed first (ASGI 2.4 OSError shape; see _send_frame).
            # There is nothing left to close (#3000).
            logger.debug("WebSocket close skipped: peer already closed (%r)", exc)

    def _outbound_buffer(self) -> OutboundBuffer[Tuple[Optional[str], Optional[bytes]]]:
        """This socket's bounded outbound buffer (#3658), made on first use."""
        owner = _real_consumer(self)
        buffer = getattr(owner, "_outbound", None)
        if buffer is None:
            buffer = OutboundBuffer(
                owner._transmit_frame,
                _frame_size,
                owner._on_outbound_overflow,
                outbound_buffer_limit(),
            )
            owner._outbound = buffer
        return buffer

    def _abandon_outbound(self) -> None:
        """Drop the frames still waiting for a socket that is gone (#3658)."""
        buffer = getattr(_real_consumer(self), "_outbound", None)
        if buffer is not None:
            buffer.abandon()

    def _on_outbound_overflow(self, pending: int, limit: int) -> None:
        """The client cannot keep up: close with 1013 so it reconnects (#3658, D12).

        Called by the buffer, which has already dropped its frames. Later sends
        are dropped from here on; the close itself runs as its own task, so the
        sender that hit the bound is not held up by a socket that is not
        reading.
        """
        self._ws_close_sent = True
        logger.warning(
            "WebSocket client is not reading fast enough: %s bytes pending over the "
            "%s-byte outbound limit; closing with %s so it reconnects and resyncs",
            pending,
            limit,
            WS_CLOSE_SLOW_CONSUMER,
        )
        self._slow_consumer_close = asyncio.ensure_future(self._close_slow_consumer())

    async def _close_slow_consumer(self) -> None:
        try:
            await self.close(code=WS_CLOSE_SLOW_CONSUMER)
        except RuntimeError as exc:
            if not _is_send_after_close_error(exc):
                raise
            logger.debug(
                "WebSocket %s close skipped: socket already closed", WS_CLOSE_SLOW_CONSUMER
            )

    async def _send_frame(
        self,
        text_data: Optional[str] = None,
        bytes_data: Optional[bytes] = None,
    ) -> None:
        """Single outbound chokepoint: drop frames once the socket is closed.

        Short-circuits when the connection is known-closed. Otherwise the
        frame goes through the socket's bounded outbound buffer (#3658), whose
        drain task sends the socket's frames in order: on an idle socket this
        call returns once the frame is sent, as before; behind a backlog it
        hands the frame off, and a backlog over
        ``DJUST_CONFIG["max_outbound_buffer_bytes"]`` closes the socket with
        1013. See :meth:`_transmit_frame` for the send-after-close handling.
        """
        owner = _real_consumer(self)
        if getattr(owner, "_ws_close_sent", False):
            logger.debug("Dropping outbound frame: WebSocket already closed")
            return
        await owner._outbound_buffer().send((text_data, bytes_data))

    async def _transmit_frame(self, frame: Tuple[Optional[str], Optional[bytes]]) -> bool:
        """Hand one frame to the ASGI server; ``False`` once the peer is gone.

        Downgrades the ASGI server's send-after-close rejections to a debug
        log — the client is gone, there is nobody to answer. Two shapes: the
        ``RuntimeError`` after the close handshake (see
        :func:`_is_send_after_close_error`), and the ``OSError`` a send raises
        once the peer has closed (ASGI 2.4; uvicorn's ``ClientDisconnected``,
        #3000). Any other ``RuntimeError`` propagates.
        """
        text_data, bytes_data = frame
        try:
            await self.send(text_data=text_data, bytes_data=bytes_data)
        except RuntimeError as exc:
            if not _is_send_after_close_error(exc):
                raise
            self._ws_close_sent = True
            logger.debug("Dropping outbound frame: WebSocket closed during send (%s)", exc)
            return False
        except OSError as exc:
            # ASGI 2.4: a send on a connection the peer has closed raises a
            # server-specific OSError subclass (uvicorn: ClientDisconnected).
            # It arrives before the app has read ``websocket.disconnect``, so
            # the dispatch loop is still alive; letting it propagate killed
            # that loop and the disconnect was never dispatched (#3000).
            self._ws_close_sent = True
            logger.debug("Dropping outbound frame: peer closed the WebSocket (%r)", exc)
            return False
        return True

    async def send_json(self, data: Dict[str, Any]) -> None:
        """Send JSON message to client with Django type support.

        A manifest equal to the one this connection last sent goes out as its
        digest (#4307). The digest is recorded only after the awaited send, so
        a concurrent sender never elides against bytes not yet on the wire.
        """
        from djust._internal.transport.parameter_metadata import elide_sent_manifest

        from .observability.tracing import phase

        with phase("send"):
            has_debug_timing = (
                isinstance(data, dict)
                and "_debug" in data
                and isinstance(data["_debug"], dict)
                and "turn_timing" in data["_debug"]
            )
            t_send0 = time.perf_counter() if has_debug_timing else 0.0
            data, sent = elide_sent_manifest(self, data)
            payload_text = json.dumps(data, cls=DjangoJSONEncoder)
            if has_debug_timing:
                from .observability.tracing import stamp_send_timing

                stamp_send_timing(data, (time.perf_counter() - t_send0) * 1000.0)
                payload_text = json.dumps(data, cls=DjangoJSONEncoder)
            await self._send_frame(text_data=payload_text)
        if sent is not None:
            self._parameter_contract_sent = sent

    @staticmethod
    def _clear_template_caches() -> int:
        """
        Clear Django's template loader caches.

        This ensures hot reload picks up template changes by clearing:
        - Template loader caches (cached_property on loaders)
        - Engine-level template caches

        Supports Django's built-in template backends:
        - django.template.backends.django.DjangoTemplates
        - django.template.backends.jinja2.Jinja2 (if installed)

        Returns:
            int: Number of caches cleared successfully
        """
        from django.template import engines

        caches_cleared = 0

        for engine in engines.all():
            if hasattr(engine, "engine"):
                try:
                    # Clear cached templates from loaders
                    if hasattr(engine.engine, "template_loaders"):
                        for loader in engine.engine.template_loaders:
                            if hasattr(loader, "reset"):
                                loader.reset()
                                caches_cleared += 1
                except Exception as e:
                    hotreload_logger.warning(
                        "Could not clear template cache for %s: %s", engine.name, e
                    )

        # The per-template render caches (JIT source, dj-model allowlist).
        from djust._internal.render.render_caches import clear_render_caches

        clear_render_caches()

        hotreload_logger.debug("Cleared %d template caches", caches_cleared)
        return caches_cleared

    async def hotreload(self, event: Dict[str, Any]) -> None:
        """Handle a hot reload broadcast: refresh every view mounted on the socket.

        A reload burst is applied once per socket (``reload_id`` dedup), then
        each view re-renders (:meth:`_hotreload_view`).
        """
        consumers = self._view_consumers()
        hvr_meta = event.get("hvr_meta")
        if hvr_meta and consumers:
            reload_id = hvr_meta.get("reload_id")
            if reload_id and reload_id == self._hvr_last_reload_id:
                # Same reload burst — already handled on this consumer.
                return
            if reload_id:
                self._hvr_last_reload_id = reload_id
        for consumer in consumers or [self]:
            await type(self)._hotreload_view(consumer, event)

    async def _hotreload_view(self, event: Dict[str, Any]) -> None:
        """
        Handle hot reload broadcast messages from channel layer for the view
        ``self`` runs.

        This is called when a file change is detected and a reload message
        is broadcast to the djust_hotreload group.

        Instead of full page reload, we re-render the view and send a VDOM patch.

        Args:
            event: Channel layer event containing 'file' key

        Raises:
            None - All exceptions are caught and trigger full reload fallback
        """
        import time
        from channels.db import database_sync_to_async
        from django.template import TemplateDoesNotExist

        file_path = event.get("file", "unknown")

        # ------------------------------------------------------------------
        # Hot View Replacement (v0.6.1) — optional pre-step
        # ------------------------------------------------------------------
        # When the watcher reloaded a LiveView module, it attaches
        # ``hvr_meta`` to the broadcast event. Try to swap the view
        # instance's ``__class__`` to the new class so subsequent event
        # handlers dispatch to the new code without losing state.
        #
        # Failure modes:
        #   - dedup hit (same reload_id already applied) → silent no-op.
        #   - module not resolvable / classes gone → fall through to the
        #     legacy template-refresh path below.
        #   - compat check rejects the swap → emit full-reload frame and
        #     return (no point re-rendering old state against new slots).
        hvr_meta = event.get("hvr_meta")
        if hvr_meta and self.view_instance:
            from djust.hot_view_replacement import (
                apply_class_swap,
                resolve_reload_pairs,
            )

            class_pairs = resolve_reload_pairs(hvr_meta)
            if class_pairs is not None:
                ok, reason = apply_class_swap(self.view_instance, class_pairs)
                if not ok:
                    hotreload_logger.info(
                        "HVR incompat: %s; falling back to full reload",
                        reason,
                    )
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return
                self._hvr_version += 1
                await self.send_json(
                    {
                        "type": "hvr-applied",
                        "view": getattr(self, "_view_path", ""),
                        "version": self._hvr_version,
                        "file": file_path,
                    }
                )
                # Continue into template-refresh path below so the
                # re-render picks up any template or computed attr
                # changes that also shipped in this burst.

        # If we have an active view, re-render and send patch
        if self.view_instance:
            start_time = time.time()

            try:
                # Clear Django's template cache so we pick up the file changes
                self._clear_template_caches()

                # Force view to reload template by clearing cached template
                if hasattr(self.view_instance, "_template"):
                    delattr(self.view_instance, "_template")

                # Get the new template content
                try:
                    from .sync_turn import sync_step

                    new_template = await database_sync_to_async(
                        sync_step(self.view_instance, "render", self.view_instance.get_template)
                    )()
                except TemplateDoesNotExist as e:
                    hotreload_logger.error("Template not found for hot reload: %s", e)
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Update the RustLiveView with the new template (keeps old VDOM for diffing!)
                if hasattr(self.view_instance, "_rust_view") and self.view_instance._rust_view:
                    hotreload_logger.debug("Updating template in existing RustLiveView")
                    await database_sync_to_async(self.view_instance._rust_view.update_template)(
                        new_template
                    )

                # Re-render the view to get patches (track time). The reloaded
                # code may change handler contracts (HVR swaps classes), so the
                # same operation captures the tree's public contracts (ADR-036).
                from djust._internal.render.background_render import direct_render_contract_fields

                hot_view, hot_runtime = self.view_instance, getattr(self, "_runtime", None)

                def _render_hot() -> Any:
                    rendered = hot_view.render_with_diff()
                    return rendered, direct_render_contract_fields(hot_view, hot_runtime)

                render_start = time.time()
                (html, patches, version), contract_fields = await database_sync_to_async(
                    _render_hot
                )()
                render_time = (time.time() - render_start) * 1000  # Convert to ms

                patch_count = len(patches) if patches else 0
                hotreload_logger.info(
                    "Generated %d patches in %.2fms, version=%d", patch_count, render_time, version
                )

                # Warn if patch generation is slow
                if render_time > 100:
                    hotreload_logger.warning(
                        "Slow patch generation: %.2fms for %s", render_time, file_path
                    )

                # Handle case where no patches are generated, or the reloaded
                # declarations cannot produce valid contracts: reload the page.
                if not patches or contract_fields is None:
                    hotreload_logger.info("No patches generated, sending full reload")
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Parse patches if they're a JSON string
                try:
                    if isinstance(patches, str):
                        patches = fast_json_loads(patches)
                except (json.JSONDecodeError, ValueError) as e:
                    hotreload_logger.error("Failed to parse patches JSON: %s", e)
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Send the patches to the client.
                # HIDDEN #1 (#1788): the hotreload patch frame is EXEMPT from the
                # client version *check* (``!data.hotreload`` in
                # ``02-response-handler.ts:58``) but it still WRITES
                # ``clientVdomVersion = data.version`` (line 77). So it MUST stamp
                # the consumer counter — otherwise the NEXT normal event would be
                # rejected against a stale client version. The separate
                # ``_hvr_version`` (``hvr-applied`` telemetry frame) is untouched.
                # Render-send: the hotreload frame is exempt from the client
                # version CHECK but it still WRITES clientVdomVersion (#1788,
                # HIDDEN #1), so it advances the client past _recovery_version.
                # Arm recovery so a later request_html serves the post-HVR HTML,
                # not a stale pre-HVR baseline (#1817). ``html`` is the pre-strip
                # render from render_with_diff() above.
                # #2215: allocate the wire version ONLY when the frame will
                # actually be sent.
                #
                # `_send_update` suppresses an empty-patch hot-reload broadcast
                # (#763) and returns early — but Python evaluates
                # `self._next_version_armed(html)` BEFORE the call, so the
                # version was consumed and recovery armed for a frame that never
                # left the socket. An unrelated file change re-renders to zero
                # patches, which is the COMMON case, so this fired on most
                # hot-reload broadcasts.
                #
                # Two consequences, and the second is why this took two years to
                # find. (1) The client's `clientVdomVersion` lags by one, so the
                # next real diff fails its `version - 1` check and costs a
                # `request_html` recovery round-trip — the exact class #1788 and
                # #1817 exist to prevent, reintroduced by argument-evaluation
                # order. (2) It is a SILENT bump: nothing reaches the socket, so
                # the frame log shows nothing and the only evidence is a version
                # that jumped. That is the #2215 signature — "clean mount, stray
                # bump, nothing in the frame log" — and it is why every
                # reproduction attempt that looked for a stray FRAME found
                # nothing.
                if self._hotreload_broadcast_suppressed(patches):
                    hotreload_logger.debug(
                        "Suppressing empty-patch hot-reload broadcast without "
                        "consuming a wire version (unrelated file: %s)",
                        file_path,
                    )
                else:
                    await self._send_update(
                        patches=patches,
                        version=self._next_version_armed(html),
                        hotreload=True,
                        file_path=file_path,
                        **contract_fields,
                    )

                total_time = (time.time() - start_time) * 1000
                hotreload_logger.info(
                    "Sent %d patches for %s (total: %.2fms)", patch_count, file_path, total_time
                )

            except Exception as e:
                # Catch-all for unexpected errors. The re-render runs the
                # view's own get_context_data, so its exception can carry
                # view values: value-free unless details are allowed (ADR-038).
                from djust._internal.exposure.diagnostics import log_failure_for

                log_failure_for(
                    hotreload_logger,
                    (self.view_instance,),
                    e,
                    "Error generating patches for %s: %s",
                    file_path,
                    e,
                    traceback=True,
                )
                # Fallback to full reload on error
                await self.send_json(
                    {
                        "type": "reload",
                        "file": file_path,
                    }
                )
        else:
            # No active view, just reload the page
            hotreload_logger.debug("No active view, sending full reload for %s", file_path)
            await self.send_json(
                {
                    "type": "reload",
                    "file": file_path,
                }
            )

    def _get_runtime(self) -> Any:
        """Lazy-construct the shared :class:`ViewRuntime` for this consumer.

        Returns the same runtime instance across calls so per-runtime state
        (e.g., ``view_instance``) survives. Introduced in #1237 for the
        ``url_change`` migration; subsequent PRs will route more WS
        verbs through the runtime.
        """
        if getattr(self, "_runtime", None) is None:
            from .renderers import get_renderer_factory
            from .runtime import WSConsumerTransport, ViewRuntime

            # ADR-019 LVN-I PR-3: handshake selects renderer factory by
            # ``?platform=html|swiftui|compose``. Unknown / missing values
            # return None → runtime defaults to HtmlRenderer at dispatch.
            # ``scope["query_string"]`` is bytes per ASGI spec.
            from urllib.parse import parse_qs

            qs = parse_qs(self.scope.get("query_string", b"").decode("utf-8", errors="ignore"))
            platform_values = qs.get("platform")
            platform = platform_values[0] if platform_values else None
            renderer_factory = get_renderer_factory(platform)

            self._runtime = ViewRuntime(
                WSConsumerTransport(self),
                scope=self.scope,
                rate_limiter=self._rate_limiter,
                renderer_factory=renderer_factory,
            )
        return self._runtime

    #: Inbound frame verbs that ``receive()`` routes through the single
    #: :meth:`ViewRuntime.dispatch_message` chokepoint (#1852) rather than a
    #: bespoke consumer handler. Keeping this as an explicit set lets a
    #: regression test pin exactly which verbs go through the chokepoint, so a
    #: future addition that forgets the routing is caught.
    #:
    #: ``event`` was added in ADR-022 Iter 2 Phase 2.3b (#1907, THE FLIP): the
    #: runtime ``dispatch_event`` is now a functional superset of the deleted
    #: bespoke ``_handle_event_inner`` (Phase 2.3a grew the event_context render
    #: lock + origin + observability, the per-render
    #: ``on_render_emitted`` / ``on_handler_timing`` folds, #1466
    #: state-save, ``dj_activity``, #1777 reauth), so every WS event now flows
    #: through the single chokepoint — the #1646 convergence.
    #:
    #: ``mount`` was added in ADR-022 Iter 3 Phase 3.3b (#1919, THE MOUNT FLIP):
    #: Phases 3.0-3.3a grew ``dispatch_mount`` into a functional superset of the
    #: deleted bespoke ``_mount_page`` body (F22 resolver, ``run_pre_mount_auth``
    #: pre-mount auth+tenant via ``_check_auth``, ``on_mount`` hooks, session +
    #: signed-snapshot restore, post-mount object-perm, ``handle_params``,
    #: the no-arm mount wire version, the sticky_hold pre-mount frame, the
    #: auth verdict→close finalize, the WS post-mount channel-layer wiring + tick +
    #: flags, the 2-queue mount-time drain) via ``WSConsumerTransport`` hooks, so
    #: every WS mount now flows through the single chokepoint — the #1646 mount
    #: convergence COMPLETE. See the routing comment in :meth:`receive`.
    RUNTIME_OWNED_VERBS = frozenset({"url_change", "event", "mount"})

    async def _dispatch_runtime_owned(self, data: Dict[str, Any]) -> None:
        """Route a runtime-owned frame through :meth:`ViewRuntime.dispatch_message`.

        This is the WS-side seam for #1852: the runtime-owned subset of
        ``receive()``'s verbs flows through the SINGLE ``dispatch_message``
        chokepoint so a future security/policy control added there auto-applies
        to the WebSocket transport. The consumer's ``view_instance`` is mirrored
        onto the shared runtime before dispatch (the runtime is the source of
        truth for ``view_instance`` once mount migrated in #1919).

        ``view_instance`` ownership INVERTS for ``mount`` (#1919, Finding B):
        ``url_change`` / ``event`` mirror consumer→runtime, but ``mount`` CREATES
        the view, and ``dispatch_mount`` early-returns when ``runtime.view_instance
        is not None`` (the legacy GET-mount double-fire guard, runtime.py). So for
        a ``mount`` frame we NULL the runtime's view first — otherwise a
        reconnect / re-mount on a runtime that already mounted once would silently
        no-op (the #560-class idempotency landmine, Finding A). The shim path
        (``_mount_page`` / ``handle_live_redirect_mount`` / ``_mount_one``) does
        the same null+readback; this is the wire-frame twin.
        """
        if data.get("type") == "mount":
            # A second mount frame replaces the mounted view: tear it down
            # first, as ``live_redirect`` does (#3245).
            await self._release_before_mount()
        runtime = self._get_runtime()
        if data.get("type") == "mount":
            runtime.view_instance = None
        else:
            runtime.view_instance = self.view_instance
        await runtime.dispatch_message(data)
        # Mount CREATES the view on the runtime (runtime→consumer read-back,
        # Finding B): mirror it back so the consumer's ``view_instance`` (read by
        # disconnect cleanup, request_html recovery, upload/presence handlers, the
        # batch collector, etc.) reflects the freshly-mounted view. On an
        # auth/hook block ``dispatch_mount`` cleared ``runtime.view_instance`` so
        # this reads back ``None`` — matching the bespoke "clear on auth fail".
        if data.get("type") == "mount":
            self.view_instance = runtime.view_instance


class LiveViewRouter:
    """
    Router for LiveView WebSocket connections.

    Maps URL patterns to LiveView classes.
    """

    _routes: Dict[str, type] = {}

    @classmethod
    def register(cls, path: str, view_class: type) -> None:
        """Register a LiveView route"""
        cls._routes[path] = view_class

    @classmethod
    def get_view(cls, path: str) -> Optional[type]:
        """Get the view class for a path"""
        return cls._routes.get(path)
