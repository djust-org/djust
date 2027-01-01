"""
Transport-agnostic runtime for djust LiveView.

This module factors view-lifecycle dispatch (``dispatch_mount``,
``dispatch_event``, ``dispatch_url_change``) out of the WebSocket consumer
and SSE views so both transports share one code path. See
ADR-016 and issue #1237.

Architecture
------------

The runtime owns the mounted ``view_instance`` and orchestrates the call
sequence (auth check -> mount -> handle_params -> render) without knowing
or caring how outbound frames reach the client. All output flows through
``self.transport.send(...)``.

Two transport adapters live alongside the runtime:

- :class:`WSConsumerTransport` wraps a ``LiveViewConsumer`` so the runtime
  can drive WebSocket frames.
- :class:`SSESessionTransport` wraps an ``SSESession`` so the runtime can
  push frames into the SSE event queue.

Both adapters expose the same minimal :class:`Transport` Protocol, which
also matches the interface ``websocket_utils._validate_event_security``
already expects (``send_error``, ``close``, ``_client_ip``).

Phasing
-------

In this PR (v0.9.2-1) only WebSocket's ``handle_url_change`` migrates to
the runtime. ``handle_event``/``_mount_page`` remain on the existing
WS-specific paths until follow-up PRs migrate them. SSE uses the runtime
for all three verbs (mount / event / url_change).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import inspect
import time
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
    Union,
)

from urllib.parse import unquote, urlsplit

from asgiref.sync import sync_to_async

from djust._internal.state import per_turn as _per_turn
from djust._internal.transport.protocol import PROTOCOL_VERSION
from djust._internal.transport.params_form import run_handle_params
from djust._internal.transport.view_hooks import call_hook
from djust._internal.transport.handler_cache import cached
from djust._internal.state.held_rows import rows_written, writes_by

if TYPE_CHECKING:
    from djust._internal.transport.async_batch import AsyncBatch

from djust._internal.state.late_save import LateSaveDropped
from djust._internal.transport.turn_ports import RuntimeTurnPort
from .rate_limit import ConnectionRateLimiter
from .security import handle_exception, sanitize_for_log
from .security.error_handling import event_error_ref
from .serialization import fast_json_loads
from .turns import Turn, current_turn, run_turn
from .validation import (
    avalidate_handler_params,
    validated_call_arguments,
)
from .websocket_utils import (
    _call_handler,
    _safe_error,
    _validate_event_security,
    get_handler_coerce_setting,
)
from djust._internal.transport.save_executor import (  # noqa: F401
    EVENT_STATE_SAVE_TIMEOUT_S,
    logger,
    explicit_state_save_timeout,
    _EXPLICIT_SAVE_DEFERRED_MESSAGE,
    ExplicitSaveDeferred,
    _await_save,
    _log_unobserved_save_failure,
    _detach_from_finished_request,
    _in_request_scoped_executor,
    _leave_request_executors,
    _SAVE_POOL_SIZE,
    _save_executor,
    _save_executor_lock,
    _close_old_connections_quietly,
    _run_with_connection_hygiene,
    _SaveExecutor,
    _request_save_executor,
    _spawn_save,
    _SAVE_START_TIMEOUT_S,
    _save_started_at,
    _save_running_for,
    _UNSAVED_NOTICE_MESSAGE,
    _REFUSALS_BEFORE_FORGET,
    _STATE_FLUSH_LOCK_WAIT_S,
    _STATE_FLUSH_RETRY_S,
    _LIVE_FLUSHES,
    _FLUSH_REQUEST_LOCK_WAIT_S,
    _UNSAVED_RUNTIMES,
    SHUTDOWN_FLUSH_DEADLINE_S,
    flush_unsaved_states,
    _load_and_name_flush_group,
    _save_session_writes,
    _save_session_writes_unless,
    _WorkReleased,
    _unless_released,
    _turn_session,
    _store_session_writes_sync,
    _session_row_gone,
    store_turn_session_writes,
    _is_refusal,
    _state_jitter,
    _EXPLICIT_MAX_DEFERRALS,
    _drop_processor_replay,
    _mints_no_client_snapshot,
    _run_explicit_save,
    _SAVE_NEVER_STARTED,
    _discard_turn_effects,
    _abandon_failed_turn,
    apply_restored_state,
    _diagnostics_policy_allows,
    _mount_tenant_scope,
    _unmount_on_failure,
    _TurnLockBusy,
    _runtime_diagnostic_scope,
    _tenant_context,
    take_consumer_view_groups,
    view_groups_of,
    _groups_of_other_views,
    leave_consumer_view_groups,
    join_view_push_group,
    join_listen_channels,
    maybe_start_tick_task,
    _DOCUMENT_HEAD_RE,
    _DOCUMENT_TITLE_RE,
    _head_title_inner,
    document_title,
    _view_document_source,
    template_source,
    _queued_title,
    navigation_title_variables,
    _title_value,
    navigation_title,
)
from djust._internal.transport.adapters import (  # noqa: F401
    Transport,
    _joins_presence_group,
    WSConsumerTransport,
    SSESessionTransport,
)
from djust._internal.transport.component_scope import (  # noqa: F401
    _COMPONENT_SLOT_PREFIX,
    _TEMPLATE_TOKEN_RE,
    _UNRESOLVED_TEMPLATE_RE,
    _release_failed_view,
    _scoped_component_for,
    _template_is_component_opaque,
    _context_changed_besides,
    _view_is_component_opaque,
    _reconstruct_explicit_page_shell,
    _CHILDLESS_TAG_LIBRARIES,
    _LIBRARY_RENDERED_TEMPLATES,
    _DJUST_LIBRARY_MODULES,
    _LIBRARY_UNSCANNED_TAGS,
    _LOAD_TAG_RE,
    _TEMPLATE_REF_RE,
    _SHELL_SCAN_MAX_TEMPLATES,
    _project_childless_libraries,
    _page_shell_may_register_children,
    _unloaded_tags_may_mount_children,
    _templates_may_register_children,
    _library_rendered_templates,
    _template_file_source,
    _source_childless_loads,
    _source_may_register_children,
    _library_is_childless,
    _explicit_descendant,
    _owned_descendants,
    _still_owned,
    _public_decorator_metadata,
    _class_decorator_metadata,
    _BACKLOG_POLL_S,
    _derive_missing_principal,
    _take_form_reset,
)
from djust._internal.transport.runtime_children import (  # noqa: F401
    _RuntimeChildrenMixin,
)
from djust._internal.transport.runtime_async import (  # noqa: F401
    _RuntimeAsyncMixin,
)
from concurrent.futures import ThreadPoolExecutor  # noqa: F401


# The tenant *bind* step (set_current_tenant) for the mount path is now
# single-sourced in djust.auth.core._bind_current_tenant, invoked by the shared
# run_pre_mount_auth sequence; the runtime no longer carries its own copy. The
# per-event / url-change re-bind still uses the _tenant_context manager above.


def _lifecycle_step(view: Any, fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` (a view's snapshot hook) as a ``"lifecycle"`` step for ``sync_to_async`` (#3637)."""
    from .sync_turn import sync_step

    return sync_step(view, "lifecycle", fn)


class ViewRuntime(_RuntimeChildrenMixin, _RuntimeAsyncMixin, RuntimeTurnPort):
    """Wire-blind runtime for a single mounted LiveView session.

    Responsible for view instantiation, auth check, mount, render, and
    all subsequent dispatch (events, URL changes). Output flows through
    ``self.transport.send(...)`` — the runtime has no notion of WebSocket
    frames or HTTP responses.

    Attributes:
        transport: The :class:`Transport` adapter for this session.
        view_instance: The mounted LiveView, or ``None`` before mount.
        session_id: Stable per-session ID, proxied from the transport.
        scope: Optional ASGI scope (only available for WS-backed runtimes).
        rate_limiter: Optional :class:`ConnectionRateLimiter` (per-session).
    """

    def __init__(
        self,
        transport: Transport,
        *,
        scope: Optional[Dict[str, Any]] = None,
        rate_limiter: Optional[ConnectionRateLimiter] = None,
        renderer_factory: Optional[Any] = None,
    ) -> None:
        self.transport = transport
        self.view_instance: Optional[Any] = None
        self.scope = scope
        self._rate_limiter = rate_limiter or ConnectionRateLimiter()
        # Stashed mount-failure error frame (set by _instantiate_view, awaited +
        # cleared by dispatch_mount). See _instantiate_view for the #1919 rationale.
        self._instantiate_error_frame: Optional[Dict[str, Any]] = None
        # NOTE: the runtime does NOT own a render lock. Render serialization is
        # consumer-owned (``LiveViewConsumer._render_lock``, websocket.py:619) and
        # SHARED with the WS-only tick / server-push / db-notify loops; a
        # runtime-local lock would be a different object and could not serialize
        # against those (#560). The transport borrows the consumer's existing lock
        # via ``transport.event_context(view)`` (ADR-022 Iter 2 Phase 2.3a, #1899).
        # ADR-019 LVN-I PR-2: Renderer factory plumbed through. Stored
        # for PR-3 (handshake) to set based on ``?platform=`` selection;
        # ``None`` means "use the default ``HtmlRenderer``" which the
        # dispatch site (``TemplateMixin.render_with_diff``) already
        # constructs inline. Type kept ``Any`` to avoid circular import
        # with ``djust.renderers``; runtime use-site will cast.
        self.renderer_factory = renderer_factory
        self._explicit_mount_binding: Any = None
        # The view a running mount admitted (see ``_unmount_on_failure``).
        self._admitted_mount_view: Any = None
        # Explicit request/auth/save state is per turn, including the work
        # before entering a transport's render lock.
        self._explicit_event_lock = asyncio.Lock()
        # #3200: the explicit save that may still be running (saves are ordered
        # per runtime), the count of committed explicit turns, and the pending
        # catch-up turn scheduled after a deferred save.
        self._explicit_save_pending: Optional["asyncio.Future[None]"] = None
        # The last deferred root save, until a save succeeds (#4095).
        self._explicit_unlanded: Any = None
        self._explicit_commits = 0
        # The request whose binding this turn's root save just checked against
        # the mount binding; read once by ``_explicit_event_snapshot`` (#3997).
        self._explicit_binding_verified: Any = None
        self._explicit_deferrals = 0
        self._explicit_catch_up: Optional["asyncio.Task[None]"] = None
        self._in_explicit_catch_up = False
        # Deferred saves (``_save_policy``, design: save frequency): the view
        # whose state a turn changed and no save has written yet, the one-shot
        # timer that flushes it, the flush it started, and consecutive failures.
        self._state_dirty_view: Any = None
        # #4164 item 1: the join of the tab's flush group, and the page's
        # "not saved yet" notice, each a task the loop must keep referenced.
        self._flush_group_task: Optional["asyncio.Future[None]"] = None
        self._unsaved_notice: Optional["asyncio.Future[None]"] = None
        self._state_timer: Optional[asyncio.TimerHandle] = None
        self._state_timer_delay: Optional[float] = None
        self._state_flush_task: Optional["asyncio.Future[Any]"] = None
        self._state_flush_failures = 0
        # The (field, limit) the page was last told was over its limit at a
        # flush; cleared by a save that lands.
        self._state_too_large_noticed: Any = None
        # Consecutive flushes refused as unauthorized (``_REFUSALS_BEFORE_FORGET``).
        self._state_flush_refusals = 0
        # #3201: vanished session key -> the replacement session this
        # connection created, so repeated mounts reuse one replacement.
        self._replacement_sessions: Dict[str, str] = {}
        # ADR-036: only transport-local advertisement state, never application
        # state or a cached owner/contract. A later render of a tree with no
        # handlers must clear a previously advertised manifest.
        self._parameter_contracts_active = False
        self._parameter_contract_view: Optional[str] = None
        # #3036: the destination page's <title>, recorded after the mount
        # render when the transport asks for it (``capture_document_title``,
        # WS: during a live_redirect mount). See ``navigation_title``.
        self.mount_document_title: Optional[str] = None
        # Server-originated turns on a transport with no channel layer (SSE,
        # #3809). ``_mount_sent_for`` is the view whose mount frame went out;
        # the tick task and the deferred-push queue and drain belong to it.
        self._mount_sent_for: Any = None
        self._tick_task: Optional["asyncio.Task[None]"] = None
        self._deferred_pushes: Optional["collections.deque[Tuple[Any, Dict[str, Any]]]"] = None
        self._push_drain_task: Optional["asyncio.Future[None]"] = None

    # ------------------------------------------------------------------ #
    # Public properties
    # ------------------------------------------------------------------ #

    @property
    def session_id(self) -> str:
        return self.transport.session_id

    # Compatibility shim — security helpers read ``_client_ip`` directly.
    @property
    def _client_ip(self) -> Optional[str]:
        return self.transport.client_ip

    # ------------------------------------------------------------------ #
    # Top-level dispatch
    # ------------------------------------------------------------------ #

    @_runtime_diagnostic_scope
    async def dispatch_message(self, data: Dict[str, Any]) -> None:
        """Route an inbound frame to the appropriate handler by ``type``.

        Unknown types emit a structured error envelope but never raise —
        this is the forward-compat seam for transports that may receive
        future frame types (uploads, presence) the runtime doesn't yet
        own.
        """
        from djust._internal.exposure.diagnostics import diagnostics_allowed

        try:
            msg_type = data.get("type")
            if msg_type == "mount":
                await self.dispatch_mount(data)
            elif msg_type == "event":
                await self.dispatch_event(data)
            elif msg_type == "url_change":
                await self.dispatch_url_change(data)
            else:
                await self.transport.send_error(f"Unknown message type: {msg_type}")
        except Exception as exc:
            if diagnostics_allowed():
                # Legacy callers keep their existing transport-specific catches.
                raise
            response = handle_exception(exc, expose_details=False, logger=logger)
            if isinstance(data, dict) and data.get("type") == "event":
                response["source"] = "event"
                raw_ref = data.get("ref")
                if type(raw_ref) is int or type(raw_ref) is float:
                    try:
                        response["ref"] = int(raw_ref)
                    except (ValueError, OverflowError):
                        # Match existing numeric refs without letting a forged
                        # NaN/infinity defeat the protected error boundary.
                        pass
            try:
                await self.transport.send(response)
            except Exception:  # noqa: BLE001 — do not leak delivery errors to outer handlers
                logger.error("Protected error response could not be delivered")
                try:
                    await self.transport.close(code=1011)
                except Exception:  # noqa: BLE001 — even close failures must be value-free
                    logger.error("Protected transport could not be closed")

    # ------------------------------------------------------------------ #
    # Mount dispatch (used by SSE in this PR; WS still uses _mount_page)
    # ------------------------------------------------------------------ #

    async def dispatch_mount(
        self,
        data: Dict[str, Any],
        *,
        turn_source: Optional[str] = None,
        reconnect: Optional[bool] = None,
    ) -> None:
        """Mount a LiveView from a mount frame, as one ``mount`` turn (ADR-044).

        Every mount entry point (page, slot, ``mount_batch``, live-redirect
        navigation, the SSE stream) comes through here, so the turn-middleware
        chain wraps them all; see :meth:`_dispatch_mount_body` for the mount.
        ``turn_source`` names the caller (``"batch"``, ``"navigation"``); a frame
        with a ``target_id`` is a ``"slot"`` mount, any other a ``"page"`` one.
        ``reconnect`` (or the client's ``reconnect`` hint) makes it a
        ``reconnect`` turn; that is informational and changes nothing else.
        """
        # Idempotent — second mount on the same runtime is a no-op (no turn).
        if self.view_instance is not None:
            return
        source = (
            turn_source
            or getattr(self.transport, "mount_turn_source", None)
            or ("slot" if data.get("target_id") is not None else "page")
        )
        if reconnect is None:
            reconnect = data.get("reconnect") is True or bool(
                getattr(self.transport, "mount_is_reconnect", False)
            )
        view_path = data.get("view")
        view_class = None
        if isinstance(view_path, str) and view_path:
            from .security.mount import resolve_view_class

            view_class = resolve_view_class(view_path).view_class
        params = data.get("params")
        turn = Turn(
            "reconnect" if reconnect else "mount",
            self.turn_transport,
            source=source,
            view_class=view_class,
            params=MappingProxyType(params) if isinstance(params, dict) else None,
            request=getattr(self.transport, "turn_request", None),
            scope=self.scope,
            session_id=self._turn_session_id(),
            port=self,
        )

        async def body(turn: Turn) -> None:
            try:
                await self._dispatch_mount_body(data)
            finally:
                turn.view = self.view_instance

        await run_turn(turn, body)

    def _turn_session_id(self) -> Optional[str]:
        try:
            return self.session_id
        except Exception:  # noqa: BLE001 - duck-typed transports may lack one
            return None

    @_mount_tenant_scope
    @_unmount_on_failure
    async def _dispatch_mount_body(self, data: Dict[str, Any]) -> None:
        """Mount a LiveView from a mount frame (the body of the ``mount`` turn).

        Idempotent: if ``view_instance`` is already set the call is a no-op.
        This protects against the legacy ``?view=`` GET-mount + new POST
        mount-frame double-fire (Risk #1 in the plan).

        Frame schema (matches WebSocket ``_mount_page`` at
        ``websocket.py:1657-1660``)::

            {
                "type": "mount",
                "view": "myapp.views.HomeView",  # dotted view path
                "params": {...},                  # initial mount kwargs
                "url": "/items/42/",              # client's window.location.pathname
                "has_prerendered": false,
                "client_timezone": "America/New_York",
            }
        """
        # Idempotent — second mount on the same runtime is a no-op.
        if self.view_instance is not None:
            return

        view_path = data.get("view")
        params: Dict[str, Any] = data.get("params", {}) or {}
        # F23 (#1819 traversal fix, parallel-path-drift #1646): the client URL is
        # attacker-controlled and is fed to RequestFactory.get() / resolve() /
        # logs / build_absolute_uri below. Validate it through the SAME shared
        # validator the WebSocket path uses (websocket._mount_page), so the SSE
        # / runtime path neutralises "/%2e%2e/admin/" identically. _build_request
        # validates again defensively.
        from .security.mount import is_view_path_allowed, validate_mount_url

        self.mount_document_title = None
        page_url = validate_mount_url(data.get("url", "/"))
        client_timezone = data.get("client_timezone")

        if not view_path:
            await self.transport.send_error("Missing view path in mount request")
            return

        # ---- Security (F22 — unsafe reflection / arbitrary module import) ----
        # Shape + allowlist gate (no import) for a clean early reject frame even
        # when a test overrides _instantiate_view. The full resolver
        # (resolve_view_class) runs inside _instantiate_view as defense in depth.
        if not is_view_path_allowed(view_path):
            logger.warning(
                "Blocked attempt to mount disallowed/uninitialized view: %s",
                sanitize_for_log(view_path),
            )
            await self.transport.send_error(
                _safe_error(f"View {view_path} is not allowed", "View not found")
            )
            return

        # ---- Instantiate view (extension hook for tests) ----
        view_instance = self._instantiate_view(view_path)
        if view_instance is None:
            # _instantiate_view stashed the error frame (#1919): AWAIT-send it HERE
            # so the send lands inside this dispatch (and, under the mount_batch
            # collector, inside the CORRECT _mount_one window — a fire-and-forget
            # send leaked a failed view's error into the next survivor's collector).
            # getattr-guarded: a MagicMock-stubbed _instantiate_view that returns a
            # view never sets it, and a stub returning None without setting it sends
            # nothing (the test contract — the stubs assert on dispatch, not frames).
            error_frame = getattr(self, "_instantiate_error_frame", None)
            if error_frame is not None:
                await self.transport.send(error_frame)
                self._instantiate_error_frame = None
            return

        from djust._internal.exposure.diagnostics import restrict_diagnostics

        restrict_diagnostics(view_instance)
        running = current_turn()
        if running is not None and running.view is None:
            running.view = view_instance

        # ---- Transport back-references on the freshly-instantiated view ----
        # ADR-022 Iter 3 Phase 3.3a (#1917, Finding B). Wire the
        # ``on_view_instantiated`` hook at the SAME point the bespoke WS
        # ``_mount_page`` stamps its consumer back-refs (websocket.py:2128 ff):
        # IMMEDIATELY after instantiation, BEFORE auth / mount /
        # render. WS: stamps ``_ws_consumer`` /
        # observability ``register_view`` / validated handshake host. SSE: no-op.
        # getattr-guarded so duck-typed test transport fakes that predate this
        # Protocol method (and the default-bearing Protocol itself) keep working.
        on_view_instantiated = getattr(self.transport, "on_view_instantiated", None)
        if on_view_instantiated is not None:
            on_view_instantiated(view_instance)
        # #4167: a live runtime mounted this view, so a ``lazy=`` child in its
        # templates is rendered (and registered) in place: nothing on a live
        # connection runs the page GET's deferred fill.
        view_instance.__dict__["_djust_live_runtime"] = True

        self.view_instance = view_instance

        # ADR-019 LVN-I: if the handshake selected a renderer (factory
        # passed in via __init__), bind it to the view so
        # TemplateMixin.render_with_diff can dispatch through it
        # instead of always constructing HtmlRenderer inline.
        if self.renderer_factory is not None:
            view_instance._djust_renderer = self.renderer_factory(view_instance)

        # Stash the client-supplied dotted view path from the mount frame so the
        # transport hook (WS ``on_view_mounted``) can derive the server-push channel
        # group name from the SAME string external broadcasters use
        # (``view_group_name(data["view"])`` — websocket.py:2172-2174 / push.py). It
        # MUST be the frame value, NOT ``module.qualname`` of the instance, because
        # ``apush_to_view("app.MyView")`` string-mangles whatever the caller passes
        # and the two must match byte-for-byte for delivery (#1919, Finding B).
        view_instance._djust_mount_view_path = view_path

        # Stash transport identity on the view (used by VDOM caching).
        view_instance._websocket_session_id = self.session_id
        # The tab the page says it is (#4106): selects one of this session's
        # own saved states. None, or a malformed one, selects nothing.
        from djust._internal.state.automatic_state import tab_id as _tab_id

        view_instance._djust_tab = _tab_id(data.get("tab"))
        view_instance._websocket_path = page_url
        # The path as ``request.path`` has it on the page's own GET.
        # ``on_view_mounted`` overwrites ``_websocket_path`` with the socket's.
        view_instance._djust_page_path = unquote(urlsplit(page_url).path)
        view_instance._websocket_query_string = ""

        # Optional client timezone (validate IANA string).
        view_instance.__dict__["_island_fills"] = data.get("islands")
        view_instance.client_timezone = None
        if client_timezone:
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(client_timezone)
                view_instance.client_timezone = client_timezone
            except Exception:
                logger.warning("Invalid client timezone: %s", client_timezone)

        # ---- Build request ----
        request = await self._build_request(page_url=page_url, params=params)
        # A view mounted beside the page view (#3252) is addressed by its slot
        # wherever the request is bound to an identity (explicit saved state,
        # client snapshots, event authorization).
        slot_target = getattr(view_instance, "_djust_slot_target", None)
        if slot_target:
            request._djust_slot_target = slot_target

        # #3201: a cookie naming a vanished session (cache flush, expiry)
        # mounts fresh under a replacement session, as the HTTP GET does,
        # instead of failing the state binding on every reconnect. Runs
        # before the pre-mount auth sequence so auth sees the re-derived
        # (anonymous) user, not the connect-time one.
        from djust._internal.exposure.auth import establish_mount_session

        presented = getattr(getattr(request, "session", None), "session_key", None)
        # A WebSocket runtime synthesizes its request (it has a scope); an
        # SSE runtime mounts on the real stream request, whose response
        # issues the replacement as a cookie (review I-b).
        replacement = await sync_to_async(establish_mount_session)(
            request,
            self._replacement_sessions.get(presented or ""),
            ephemeral=self.scope is not None,
        )
        if replacement and presented:
            self._replacement_sessions[presented] = replacement

        try:
            view_instance.request = request
            # The Django session key the view mounted under; None/empty for an
            # anonymous session.
            session_obj = getattr(request, "session", None)
            view_instance._django_session_key = (
                getattr(session_obj, "session_key", None) if session_obj is not None else None
            )
            if hasattr(view_instance, "_initialize_temporary_assigns"):
                await sync_to_async(view_instance._initialize_temporary_assigns)()
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=view_path,
                logger=logger,
                log_message=f"Error initializing {sanitize_for_log(view_path)}",
                expose_details=_diagnostics_policy_allows(view_instance),
            )
            await self.transport.send(response)
            self.view_instance = None
            return

        # ---- Pre-mount security sequence (auth + tenant resolve/bind) ----
        # _check_auth runs the shared djust.auth.core.run_pre_mount_auth sequence
        # (auth via check_view_auth, then — only on auth success — _ensure_tenant
        # + the tenant ContextVar bind). Single-sourcing the SEQUENCE with the WS
        # + SSE mount paths means a future edit cannot reorder the steps or drop
        # one on this path (#1646 / #1853). The runtime-specific verdict→frame
        # mapping (error frame / navigate frame / tenant-error envelope) stays
        # inside _check_auth; it remains the mockable auth seam tests stub.
        redirect_or_block = await self._check_auth(request)
        if redirect_or_block is not None:
            # _check_auth already pushed the appropriate frame.
            self.view_instance = None
            return

        # ---- on_mount hooks (after auth, before mount) ----
        # Ported from WS _mount_page (websocket.py:2383-2401), placed at the
        # SAME point: AFTER the pre-mount auth sequence, BEFORE mount(). The
        # registered ``on_mount`` hooks (djust.hooks.run_on_mount_hooks) run
        # against the live view + request and may return a redirect URL.
        #
        # Transport-agnostic redirect handling: the runtime emits the navigate
        # frame, then the ``finalize_mount_auth`` hook (#1917, Finding E) applies
        # the transport-level ``close(4403)`` — WS gated on
        # ``not _mounting_in_batch`` (#291 / #1780: a batched login-required view
        # reports as ``navigate[]`` and closing would kill sibling mounts);
        # SSE no-op. The ``"hook_redirect"`` verdict honors the SAME batch gate as
        # the auth ``"redirect"`` verdict (websocket.py:2389-2400). The hook is
        # called BEFORE clearing ``view_instance`` so the WS impl's view arg is
        # valid (it routes the close through the consumer regardless).
        from .hooks import run_on_mount_hooks

        # mount() and the on_mount hooks take each repeated query key's LAST
        # value, as in 1.3; handle_params() alone gets the list (#4125).
        last_values = {
            key: (value[-1] if value else "") if isinstance(value, list) else value
            for key, value in params.items()
        }
        hook_redirect = await sync_to_async(run_on_mount_hooks)(
            view_instance, request, **last_values
        )
        if hook_redirect:
            if not await self._refused_view("redirect", hook_redirect):
                await self._send_navigate(hook_redirect)
            await self._finalize_mount_auth("hook_redirect")
            self.view_instance = None
            return
        # ---- End on_mount hooks ----

        # After every admission decision (the auth sequence and the on_mount
        # hooks judged the request as the stack built it), before mount().
        await sync_to_async(_derive_missing_principal)(request)

        # Transport-specific identity + post-mount setup hook (#1887 / #1919):
        # SSE stamps _sse_session_id / _sse_session + the real query string here so
        # the converged runtime mount preserves everything legacy _sse_mount_view
        # exposed. WS performs its post-mount channel-layer wiring (view/presence/
        # db_notify group_add), tick-task start, and real-scope
        # path/query-string stamps (ADR-022 Iter 3 Phase 3.3b, Finding B residual).
        # Async (the WS impl awaits group_add). getattr-guarded + awaitable-guarded
        # so duck-typed test transport fakes that predate this Protocol method (or
        # still expose a SYNC no-op) keep working.
        #
        # Runs only once the pre-mount auth sequence and the on_mount hooks have
        # admitted the view: a view that is redirected or refused never joins the
        # view / presence / db_notify groups, never starts a tick task, and never
        # becomes the SSE session's mounted view. Still BEFORE state restore and
        # mount(), so the db_notify join reads ``_listen_channels`` at the same
        # point it always has.
        self._admitted_mount_view = view_instance
        on_view_mounted = getattr(self.transport, "on_view_mounted", None)
        if on_view_mounted is not None:
            result = on_view_mounted(view_instance)
            if inspect.isawaitable(result):
                await result

        # ---- Mount kwargs ----
        mount_kwargs = dict(last_values)
        url_kwargs = self._resolve_url_kwargs(page_url)
        if url_kwargs:
            mount_kwargs.update(url_kwargs)

        # Whether saved state was put back over mount(): handle_restore() then
        # runs after the object-permission check (#4088).
        run_restore_hook = False

        # ADR-035: a view that looks its object up from the route gets only the
        # kwargs of its own route, never client params. Bound before mount().
        bind_route = getattr(view_instance, "_djust_bind_route_kwargs", None)
        if callable(bind_route):
            bind_route(self._own_route_kwargs(view_instance, page_url))

        try:
            await call_hook(view_instance.mount, request, **mount_kwargs)
            # Which ``_private`` attributes mount() created (saved with the
            # view's state, #4107). A view object that is not a LiveView (the
            # runtime only needs mount/render of it) has no such record, and
            # nothing of it is saved.
            snapshot_private = getattr(view_instance, "_snapshot_user_private_attrs", None)
            if callable(snapshot_private):
                snapshot_private()
            from djust._internal.exposure.sessions import load_server_state

            if callable(getattr(view_instance, "resolve_tenant", None)):
                request.tenant = getattr(view_instance, "_tenant", None)
            # #4164 item 1: the serial of the last state the page was shown
            # (a reconnect sends it). When the store is behind it, the tab's
            # other connection is asked to save first.
            page_serial = data.get("state_serial") if not slot_target else None
            if type(page_serial) is not int or page_serial <= 0:
                page_serial = None
            from djust._internal.state.save_policy import holder_claims

            if page_serial is not None and holder_claims(view_instance):
                from djust._internal.state.state_flush_request import request_flush

                await request_flush(view_instance, request, page_serial)
            if (
                page_serial is None
                and not slot_target
                and data.get("reconnect") is not True
                and not getattr(self.transport, "mount_is_reconnect", False)
            ):
                # The page's first connection: its holder record may ride on
                # its first save instead of a write now (#4401).
                from djust._internal.state.automatic_state import FIRST_PAGE_MOUNT

                view_instance.__dict__[FIRST_PAGE_MOUNT] = True
            restored = await sync_to_async(_load_and_name_flush_group)(
                load_server_state, view_instance, request
            )
            if page_serial is not None:
                from djust._internal.state.automatic_state import turn_serial

                restored_serial = turn_serial(view_instance)
                if (
                    restored_serial is not None
                    and restored_serial < page_serial <= restored_serial + 1
                ):
                    view_instance.__dict__["_djust_not_restored"] = True
            from django.conf import settings

            client_state_restored = False
            incoming = data.get("state_snapshot")
            if (
                getattr(settings, "DJUST_STATE_SNAPSHOT_ENABLED", True)
                and not slot_target
                and type(incoming) is dict
                and incoming.get("view_slug") == view_path
                and await sync_to_async(
                    _lifecycle_step(view_instance, view_instance._should_restore_snapshot)
                )(request)
            ):
                from djust._internal.exposure.snapshots import snapshot_codec

                codec = await sync_to_async(snapshot_codec)(view_instance, request)
                client_values = codec.restore(incoming.get("state_json")) if codec else None
                if client_values is not None:
                    client_state_restored = bool(client_values)
                    # Server/client fields are disjoint by declaration;
                    # both dictionaries are completely validated first.
                    restored = {**(restored or {}), **client_values}
            if restored is not None:
                # #3989: the declared state came back AFTER mount() ran, so
                # mount() never saw it. The ``handle_restore`` hook lets the
                # view act on what was restored (read rows again from a
                # restored id, clear a persisted "running" flag whose work
                # did not survive). It runs below, after handle_params(),
                # the saved state's re-apply and the object-permission
                # check: the order of the HTTP fallback (mixins/request.py)
                # and an embedded child (templatetags/live_tags.py), so the
                # hook sees the same view on every transport (#4088).
                await apply_restored_state(view_instance, restored, request, run_hook=False)
                run_restore_hook = True
                # #1977: the client's DOM predates this restore, so the
                # Rust diff baseline primed by the mount render does not
                # match it. The first event after the restore must send
                # full HTML, not a patch against that stale baseline. The
                # mount render reads the flag and never resets it; the
                # first event's render consumes it. Not when the restore
                # put back exactly what mount() built (#4107): the page
                # GET saved that state and rendered the page from it, so
                # the browser's DOM and the baseline already agree.
                if client_state_restored or view_instance.__dict__.get(
                    "_djust_restore_changed_view", True
                ):
                    view_instance._force_full_html = True
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=view_path,
                logger=logger,
                log_message=f"Error in {sanitize_for_log(view_path)}.mount()",
                expose_details=_diagnostics_policy_allows(view_instance),
            )
            await self._fail_mount(view_instance, exc, response)
            return

        # ---- Mount-request stash + dirty/private baselines (ADR-022 Iter 3
        # Phase 3.0 transport-agnostic grows) ----
        # Ported from WS _mount_page (websocket.py:2596-2603), placed at the
        # SAME point: AFTER mount(), BEFORE handle_params. The object-permission
        # check runs after handle_params (below); a denial there clears the
        # explicit binding set here along with the view.
        #
        # #1895: stash the mount request + kwargs on the view, for the code
        # that needs the request a view was mounted under after the mount
        # (its path and session). Behavioral-parity pin in
        # test_transport_behavioral_parity.py (gate-off: delete this stash → the
        # mount-stash net goes RED).
        view_instance._djust_mount_request = request
        view_instance._djust_mount_kwargs = mount_kwargs
        from djust._internal.exposure.sessions import request_binding

        if callable(getattr(view_instance, "resolve_tenant", None)):
            request.tenant = getattr(view_instance, "_tenant", None)
        self._explicit_mount_binding = await sync_to_async(request_binding)(request)

        # _capture_dirty_baseline: record the dirty-tracking baseline so
        # subsequent renders/change-detection see the correct "since mount"
        # delta. A pure view method (no transport), hasattr-guarded to stay safe
        # against duck-typed test views.
        if hasattr(view_instance, "_capture_dirty_baseline"):
            await sync_to_async(view_instance._capture_dirty_baseline)()

        # ---- handle_params (Phoenix-parity, fixes #1237 bug 3) ----
        try:
            from urllib.parse import urlencode

            query_string = urlencode(params, doseq=True) if params else ""
            uri = f"{page_url}?{query_string}" if query_string else page_url
            await run_handle_params(view_instance, params, uri)
            # #4107: what a handler set (restored above) goes back over the
            # defaults handle_params() just assigned; a declared
            # persist="server" field keeps the URL's value (#3624).
            from djust._internal.exposure.sessions import reapply_saved_state

            reapply_saved_state(view_instance)
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=view_path,
                logger=logger,
                log_message=f"Error in {sanitize_for_log(view_path)}.handle_params()",
                expose_details=_diagnostics_policy_allows(view_instance),
            )
            await self._fail_mount(view_instance, exc, response)
            return

        # ---- Object-permission check (ADR-017 §Decision 5) ----
        # Runs AFTER mount() AND handle_params(), before connected() and the
        # first render — the same order as the HTTP GET render
        # (RequestMixin.get) and dispatch_url_change. get_object() may read
        # access-determining state that handle_params() sets from the mount
        # frame's params (e.g. ``self.doc_id`` from ``?id=``), so checking any
        # earlier would authorize the pre-params object and then render the one
        # the params selected. The ADR-035 one-shot verdict a managed-object
        # view leaves in mount() is consumed here, as on HTTP GET.
        # Routed through the shared enforce_object_permission chokepoint so the
        # runtime path cannot drift from WS/SSE/API (#1646). No-op for views
        # that don't override get_object. Fail-closed: the chokepoint maps a
        # None request / any non-PermissionDenied get_object failure to denial;
        # the raised PermissionDenied becomes the permission_denied error frame
        # (matching dispatch_url_change).
        from django.core.exceptions import PermissionDenied

        from .auth.core import enforce_object_permission

        try:
            await sync_to_async(enforce_object_permission)(view_instance, request)
        except PermissionDenied:
            logger.info(
                "Object-permission denied for %s (runtime mount)",
                view_instance.__class__.__name__,
            )
            if not await self._refused_view("permission_denied"):
                await self.transport.send_error(
                    "Access denied for this object.", code="permission_denied"
                )
            # ADR-022 Iter 3 Phase 3.3b (#1919, Finding E): the runtime sent the
            # error frame; finalize_mount_auth adds the transport-level
            # ``close(4403)`` the bespoke WS _mount_page performed UNCONDITIONALLY
            # on an object-perm denial (websocket.py:2622 — matching the
            # PermissionDenied verdict, NOT the batch-gated redirect verdicts). SSE
            # no-op. Without this the WS socket stayed open after a denied mount
            # (the test_object_permission_denied_mount_refused net).
            # mount() ran: undo what it and the transport set up (tick,
            # groups, presence), as for a mount that raised.
            await self._on_mount_failed(view_instance)
            await self._finalize_mount_auth("permission_denied")
            self.view_instance = None
            self._explicit_mount_binding = None
            await _release_failed_view(view_instance)
            return

        # ---- handle_restore() (#3989, #4088) ----
        # One order on every transport: mount() (or the restore), the saved
        # state put back, handle_params(), the saved state re-applied, the
        # object-permission check, then this hook, so it reads from the state
        # the view will render and never for a denied object. The HTTP fallback
        # (mixins/request.py) and an embedded child (templatetags/live_tags.py)
        # call it at the same point.
        if run_restore_hook:
            handle_restore = getattr(view_instance, "handle_restore", None)
            if callable(handle_restore):
                try:
                    await call_hook(handle_restore, request)
                except Exception as exc:
                    response = handle_exception(
                        exc,
                        error_type="mount",
                        view_class=view_path,
                        logger=logger,
                        log_message=f"Error in {sanitize_for_log(view_path)}.handle_restore()",
                        expose_details=_diagnostics_policy_allows(view_instance),
                    )
                    await self._fail_mount(view_instance, exc, response)
                    return
        # ---- connected() view hook (#3007) ----
        # The live mount only: the view is admitted, set up (mount() or a
        # restore) and its URL state applied, and has not rendered yet, so
        # state the hook sets is in the first frame. A failure fails the mount
        # like one from mount(); the view still gets its disconnected().
        try:
            from djust._internal.transport.child_lifecycle import begin_live_connection

            connected_hook = begin_live_connection(view_instance)
            if connected_hook is not None:
                await sync_to_async(connected_hook)()
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=view_path,
                logger=logger,
                log_message=f"Error in {sanitize_for_log(view_path)}.connected()",
                expose_details=_diagnostics_policy_allows(view_instance),
            )
            await self._fail_mount(view_instance, exc, response)
            return

        # ---- Initial render ----
        rust_version = 1
        # The page root's own dj-poll attributes, for the mount frame.
        root_poll: Optional[Dict[str, str]] = None
        from .mixins.template import _root_poll_attrs

        try:
            if hasattr(view_instance, "_initialize_rust_view"):
                await sync_to_async(view_instance._initialize_rust_view)(request)
            if hasattr(view_instance, "_sync_state_to_rust"):
                await sync_to_async(view_instance._sync_state_to_rust)()
            # ADR-019 LVN: capture patches (was discarded as ``_patches``) — for
            # native renderers (NativeRenderer) ``html`` is empty and the wire
            # payload is the patch list, shipped on the mount frame below so the
            # native client can bootstrap its widget tree on connect.
            from djust._internal.render.child_rendering import render_view_with_diff

            # ADR-038 E3-6: the page shell stays in the browser across
            # a (re)connect, but this is a new root instance. Render the
            # full page once, as the HTTP GET does, so explicit
            # page-shell children are reconstructed from their stored
            # state and registered for routing.
            await sync_to_async(_reconstruct_explicit_page_shell)(view_instance, request)
            html, render_patches, rust_version = await sync_to_async(render_view_with_diff)(
                view_instance
            )
            rendered_root = html
            if hasattr(view_instance, "_strip_comments_and_whitespace"):
                html = await sync_to_async(view_instance._strip_comments_and_whitespace)(html)
            if hasattr(view_instance, "_extract_liveview_content"):
                root_poll = _root_poll_attrs(html)
                html = await sync_to_async(view_instance._extract_liveview_content)(html)
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="render",
                view_class=view_path,
                logger=logger,
                log_message=f"Error rendering {sanitize_for_log(view_path)}",
                expose_details=_diagnostics_policy_allows(view_instance),
            )
            await self._fail_mount(view_instance, exc, response)
            return

        # #3036: a live_redirect mount records the destination page's
        # <title>; the WS consumer sends it when the view queued none.
        # Skipped when the view already queued its own title, which wins.
        if getattr(self.transport, "capture_document_title", False) and not _queued_title(
            view_instance
        ):
            self.mount_document_title = await sync_to_async(navigation_title)(view_instance)

        # #3036: a live_redirect mount also names the destination's page
        # shell, so the client can fall back to a full load when the document
        # it holds loads different stylesheets or scripts. See ``_page_shell``.
        page_shell_fingerprint: Optional[str] = None
        if getattr(self.transport, "capture_page_shell", False):
            from djust._internal.render.page_shell import page_shell

            page_shell_fingerprint = await sync_to_async(page_shell)(view_instance)

        # ---- Post-render mount hook (#1917, Finding B residual) ----
        # ``on_mount_render_ready`` runs AFTER the render produced ``html`` but
        # BEFORE the mount frame is sent, so a transport can adjust the outgoing
        # HTML and/or emit pre-mount frames at the WS-faithful position
        # (websocket.py:2836-2903 emits the ``sticky_hold`` frame here, BEFORE the
        # mount frame — the ordering the client's reattachStickyAfterMount needs).
        # WS: sticky preservation + ``sticky_hold``; SSE: returns ``html``
        # unchanged. getattr-guarded for duck-typed test fakes.
        on_mount_render_ready = getattr(self.transport, "on_mount_render_ready", None)
        if on_mount_render_ready is not None:
            html = await on_mount_render_ready(view_instance, html)

        if not await self._persist_explicit_children_after_event(
            view_instance, request=request, mounted=False
        ):
            return

        # ---- Mount-frame wire version (#1917, Finding C) ----
        # ``next_mount_version`` stamps the baseline the client calibrates to. WS:
        # the consumer-owned monotonic ``_next_version()`` (NO arm — mount has no
        # prior frame to recover to, websocket.py:2746). SSE: the raw Rust
        # ``render_with_diff()`` version (``rust_version``), unchanged. Crucially
        # this is the NO-ARM mount baseline — it does NOT route through the ARMING
        # wire-version helper the event path uses (mount has no prior frame to
        # recover to). getattr-guarded: a transport without the hook falls back to
        # the raw Rust version (the pre-3.3a inline behavior).
        next_mount_version = getattr(self.transport, "next_mount_version", None)
        if next_mount_version is not None:
            version = next_mount_version(html, rust_version)
        else:
            version = rust_version

        mount_msg: Dict[str, Any] = {
            "type": "mount",
            "session_id": self.session_id,
            "view": view_path,
            "version": version,
            # #3658: the client reloads when this differs from its own.
            "protocol": PROTOCOL_VERSION,
        }
        if getattr(view_instance, "_explicit_child_vdom_tracking", False):
            # Only committed render-issued locations enter the mount protocol.
            # This contains no state, mount inputs, or restoration authority.
            mount_msg["owned_children"] = [
                [child._view_id, node_id]
                for node_id, child in view_instance._explicit_child_vdom_bindings.items()
            ]
        if page_shell_fingerprint:
            mount_msg["page_shell"] = page_shell_fingerprint
        if root_poll is not None and html:
            # The root's own dj-poll: the client applies it to the root element,
            # which a mount (content only) leaves as the previous view had it.
            mount_msg["root_poll"] = root_poll

        # The mount frame carries the freshly rendered HTML: restored declared
        # state can combine fresh server state and a client snapshot, and HTML
        # the client already holds is not proof that it matches. The one proof
        # is the token of the page GET's render (``_render_digest``), echoed by
        # a client whose DOM still has that render's shape: when this render is
        # the same one, the frame names it instead of repeating it.
        if html is not None:
            unchanged = False
            if data.get("render_digest") and not slot_target:
                from djust._internal.render.render_digest import unchanged_mount

                unchanged = await sync_to_async(unchanged_mount)(
                    view_instance,
                    request,
                    rendered_root,
                    html,
                    data["render_digest"],
                    data.get("render_elements"),
                )
            if unchanged:
                mount_msg["unchanged"] = True
            else:
                mount_msg["html"] = html
            mount_msg["has_ids"] = "dj-id=" in html
            if getattr(view_instance, "_component_bindings", {}):
                # This fresh HTML establishes the current diff baseline; an
                # unchanged native observation must not force another render.
                view_instance._force_full_html = False

        # ADR-019 LVN: for native renderers (NativeRenderer), ``html`` is empty and
        # the wire payload is patches. Ship them in the mount frame so the native
        # client can bootstrap its widget tree on connect (the browser/HTML path
        # needs ``html`` only — patches arrive on subsequent updates). ``render_patches``
        # was captured at the render call above; not every render branch sets it, so
        # read it via ``locals()`` and only attach when a non-HTML renderer is bound
        # and patches are present + non-empty.
        if getattr(view_instance, "_djust_renderer", None) is not None and locals().get(
            "render_patches"
        ):
            mount_msg["patches"] = locals()["render_patches"]

        # state_snapshot_signed EMIT. An explicit view with ``persist="client"``
        # fields ships their signed token on the mount frame; the client stores
        # it verbatim and echoes it back on the next back-navigation, where the
        # restore above verifies it. Every other explicit mount ships null,
        # which clears a token the browser still holds. Emission can never
        # break the mount (#1788 posture).
        from django.conf import settings

        # Clear stale browser state when capture is disabled or unavailable.
        mount_msg["state_snapshot_signed"] = None
        if getattr(settings, "DJUST_STATE_SNAPSHOT_ENABLED", True):
            from djust._internal.exposure.snapshots import snapshot_codec

            try:
                codec = await sync_to_async(snapshot_codec)(view_instance, request)
                if codec is not None:
                    mount_msg["state_snapshot_signed"] = await sync_to_async(codec.capture)(
                        view_instance
                    )
            except Exception:
                # No repr or traceback: descriptor factories and codec
                # failures can contain server-only values.
                logger.warning("Explicit client snapshot unavailable; cached snapshot invalidated")

        # A view beside the page view (#3252) ships no navigation snapshot, not
        # even the null that clears one: the client keeps one token per view
        # class for the page view, which a sibling of that class would overwrite
        # or revoke.
        if slot_target:
            mount_msg.pop("state_snapshot_signed", None)
        else:
            from djust._internal.state.automatic_state import turn_serial

            serial = turn_serial(view_instance)
            if serial is not None:
                mount_msg["state_serial"] = serial

        # ADR-038 D-b / D-n: value-free service-worker cache signals — an
        # ineligibility marker for explicit pages, an HMAC identity marker the
        # client compares to clear caches on identity change or logout, and
        # the snapshot lifetime when a snapshot is shipped. Never breaks mount.
        try:
            from .security.service_worker import mount_frame_metadata

            mount_msg.update(
                await sync_to_async(mount_frame_metadata)(
                    view_instance, request, mount_msg.get("state_snapshot_signed")
                )
            )
        except Exception:  # noqa: BLE001 — value-free; fail closed on eligibility
            logger.warning("Service-worker cache metadata unavailable for mount")
            mount_msg["sw_cache"] = "no-store"

        # #2966: dj-track-static. A reconnecting client sends the tracked asset
        # URLs its page loaded; report the ones the current static manifest
        # has replaced. Additive, and absent for pages that track nothing.
        track_static = data.get("track_static")
        if track_static:
            try:
                from djust._internal.render.track_static import stale_static_urls

                stale_static = stale_static_urls(track_static)
                if stale_static:
                    mount_msg["stale_static"] = stale_static
            except Exception:  # noqa: BLE001 — an asset check must never break mount
                logger.warning("dj-track-static check failed; no stale assets reported")

        # handler_config (#2656) — @debounce / @throttle metadata for the
        # client-side rate-limit gate in src/05-handler-rate-limit.ts. On the
        # mount frame deliberately: it is
        # CSP-strict (no inline <script>) and survives the #1610 mount morph,
        # unlike the `window.handlerMetadata` script tag, which the client
        # now reads only as an HTTP-path fallback.
        handler_config = self._extract_handler_config(view_instance)
        if handler_config:
            mount_msg["handler_config"] = handler_config

        # ADR-036: public input contracts retain their dispatch owner rather
        # than being merged into the global handler-name rate-limit map.
        from djust._internal.transport.parameter_metadata import parameter_contract_manifest

        parameter_contracts = parameter_contract_manifest(view_instance)
        self._parameter_contracts_active = parameter_contracts is not None
        self._parameter_contract_view = view_path
        if parameter_contracts is not None:
            mount_msg["parameter_contracts"] = parameter_contracts

        # optimistic_rules (DEP-002, WS websocket.py:2823-2826) — descriptor
        # components with tier="optimistic" ship their client-side rules on the
        # mount frame so the client can apply an optimistic UI update before the
        # server round-trip.
        optimistic_rules = self._extract_optimistic_rules(view_instance)
        if optimistic_rules:
            mount_msg["optimistic_rules"] = optimistic_rules

        # upload_configs (WS websocket.py:2828-2834) — views using UploadMixin
        # ship their upload configuration so the client knows the accept/size
        # constraints before the first upload frame.
        upload_manager = getattr(view_instance, "_upload_manager", None)
        if upload_manager:
            upload_state = upload_manager.get_upload_state()
            if upload_state:
                mount_msg["upload_configs"] = {
                    name: info["config"] for name, info in upload_state.items()
                }

        await self.transport.send(mount_msg)
        if view_instance.__dict__.pop("_djust_not_restored", False):
            # #4164 item 1: the restore is behind what the page showed.
            from djust._internal.state.state_flush_request import (
                NOT_RESTORED_CODE,
                NOT_RESTORED_MESSAGE,
            )

            logger.info("djust: a reconnect restored an older state than its page showed")
            await self.transport.send_error(
                NOT_RESTORED_MESSAGE,
                code=NOT_RESTORED_CODE,
                transient=True,
                source="async",
                view=view_path,
            )
        # #4181: a carried sticky child whose updatable inputs this page changed
        # took them through ``_on_sticky_update``; the browser reattached its old
        # DOM with the mount frame, so it is re-rendered right after it.
        for child in view_instance.__dict__.pop("_djust_sticky_refresh", None) or ():
            slot = getattr(child, "_view_id", None)
            if slot is None or view_instance._get_all_child_views().get(slot) is not child:
                continue
            try:
                from .websocket import render_embedded_child_html

                html = await sync_to_async(render_embedded_child_html)(child)
            except Exception:  # noqa: BLE001 — application render errors may carry values
                logger.error("Sticky child refresh after navigation failed")
                continue
            # Its own frame, no effects: mount drains only push events (below).
            from djust._internal.render.render_frame import render_frame

            await self.transport.send(render_frame(source="mount", view_id=slot, html=html))
        # From here a server-originated turn (push / tick, #3809) may address
        # this view: before the mount frame the client has nothing to patch.
        self._mount_sent_for = view_instance
        if self._deferred_pushes:
            # Pushes that arrived while mount() ran (#3885), in arrival order.
            self._start_push_drain()
        logger.info(
            "Runtime: mounted view %s (session %s)",
            sanitize_for_log(view_path),
            sanitize_for_log(self.session_id),
        )

        # Mount-time queue drain (ADR-022 Iter 3 Phase 3.0, WS
        # websocket.py:2916-2917). Drain push events queued during mount()/on_mount
        # hooks (#1283) and dispatch any start_async()/assign_async() callbacks
        # scheduled in mount() (#1280), AFTER the mount frame establishes the view
        # on the client. CRITICAL (#1391 source-grep pin moved to this location in
        # test_handle_mount_drains_queues.py): WS mount drains ONLY these two
        # queues — NOT the 8-queue ``_flush_all_pending`` that the turn-end event
        # path uses. Preserve EXACTLY: mount establishes the baseline, it does not
        # run a full event turn-end flush. ``_flush_push_events`` is sync (queues
        # the sends fire-and-forget); ``_dispatch_async_work`` takes the event_name
        # (None at mount).
        await self._send_effects("mount", kinds=("push_event",))
        self._dispatch_async_work(None)

    # ------------------------------------------------------------------ #
    # Event dispatch (used by SSE in this PR; WS still uses handle_event)
    # ------------------------------------------------------------------ #

    @_runtime_diagnostic_scope
    async def dispatch_event(self, data: Dict[str, Any], *, turn_source: str = "client") -> None:
        """Dispatch a client event to the mounted view, as one ``event`` turn (ADR-044).

        Frame schema::

            {
                "type": "event",
                "event": "increment",
                "params": {"amount": 1, ...},
            }

        Returns ``noop`` on no-state-change, ``patch`` on diff-able render,
        ``html_update`` otherwise. Mirrors the simplified single-view path
        from the legacy ``_sse_handle_event``.

        Wrapped in the tenant context (Finding #6) so the handler + render see
        the correct tenant in the tenant-scoped managers, cleared on exit.
        """
        explicit_request = None
        view = self.view_instance
        if view is not None:
            try:
                # Capture the current POST before waiting on another turn's
                # lock (or a middleware's await). A later POST may replace the
                # SSE session's request slot.
                explicit_request = await self.transport.explicit_event_request(view)
            except Exception:
                # The inner fail-closed gate emits a static denial for None.
                explicit_request = None

        async def body(turn: Turn) -> None:
            tenant = getattr(self.view_instance, "_tenant", None) if self.view_instance else None
            with _tenant_context(tenant):
                await self._dispatch_event_inner(data, explicit_request=explicit_request)

        if view is None:
            # No view, no view code: the inner path answers "not mounted".
            await body(None)  # type: ignore[arg-type]
            return
        event_name = data.get("event")
        params = data.get("params")
        await run_turn(
            Turn(
                "event",
                self.turn_transport,
                source=turn_source,
                view=view,
                event=event_name if isinstance(event_name, str) else None,
                params=MappingProxyType(params) if isinstance(params, dict) else None,
                scope=self.scope,
                session_id=self._turn_session_id(),
                port=self,
                ref=data.get("ref"),
            ),
            body,
        )

    async def _dispatch_event_inner(
        self, data: Dict[str, Any], *, explicit_request: Any = None
    ) -> None:
        """Event dispatch body (see :meth:`dispatch_event` for the tenant wrapper).

        The handler + render runs inside ``transport.event_context(view)`` (ADR-022
        Iter 2 Phase 2.3a, #1899): on WS this BORROWS the consumer's existing
        ``_render_lock`` + sets ``_processing_user_event`` + the #1677 origin
        channel + observability scopes, so a WS event routed here in the Phase
        2.3b flip serializes against the WS-only tick / server-push / db-notify
        render loops identically (the #560 guard). SSE holds its session lock. The
        view-mounted check runs OUTSIDE the context (we need a non-None view to
        borrow its lock — matching WS, which acquires only after the view exists).
        """
        if not self.view_instance:
            await self.transport.send_error("View not mounted. Please reload the page.")
            return

        explicit_lock = self._explicit_event_lock
        async with explicit_lock, self.transport.event_context(self.view_instance):
            if self.view_instance is None:
                return
            try:
                from djust._internal.exposure.auth import aauthorize_event

                authorized_request = await aauthorize_event(
                    self.view_instance, explicit_request, self._explicit_mount_binding
                )
                self.view_instance._djust_event_request = authorized_request
            except Exception:
                # No exception text/traceback: auth providers may include
                # credentials or other internal state in their exceptions.
                self.view_instance = None
                await self.transport.send_error(
                    "Event authorization failed. Please reload the page.",
                    code="permission_denied",
                )
                await self.transport.close(code=4403)
                return
            try:
                # #4322: an error frame sent during this turn echoes its ref.
                with event_error_ref(data.get("ref")):
                    await self._dispatch_event_render(data)
            finally:
                if self.view_instance is not None:
                    self.view_instance.__dict__.pop("_djust_event_request", None)

    @_runtime_diagnostic_scope
    async def _dispatch_event_render(self, data: Dict[str, Any]) -> None:
        """Parse, validate, run the handler, and render one event turn.

        Always invoked inside ``transport.event_context`` (see
        :meth:`_dispatch_event_inner`) so the render serialization + observability
        scope is established for the whole handler+render turn."""
        from djust._internal.exposure.diagnostics import restrict_diagnostics

        event_name = data.get("event")
        params: Dict[str, Any] = dict(data.get("params") or {})

        # Event ref echo (#560, ADR-022 Iter 2 Phase 2.0): the client sends a
        # monotonic ``ref`` with each event so it can match responses to requests
        # and distinguish event responses from out-of-band tick / broadcast /
        # async pushes. The runtime echoes it back on BOTH the noop and the
        # update frame (mirrors WS handle_event websocket.py:3119-3121 + the
        # _send_noop / _send_update ref echo at websocket.py:776-780 / 1381-1403).
        # Coerce to int to prevent type confusion (the int/float-only WS rule).
        raw_ref = data.get("ref")
        event_ref: Optional[int] = int(raw_ref) if isinstance(raw_ref, (int, float)) else None

        if not event_name:
            await self.transport.send_error("Missing 'event' field")
            return

        # Bind the mounted view to a local non-None handle. _dispatch_event_render
        # is only ever entered from _dispatch_event_inner AFTER its
        # `if not self.view_instance: return` guard (and inside event_context,
        # which holds the render lock so view_instance can't be nulled mid-turn),
        # so this guard never fires in practice — it narrows Optional[Any] for the
        # type checker and is behavior-equivalent to the caller's contract.
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            await self.transport.send_error("View not mounted. Please reload the page.")
            return

        start_time = time.perf_counter()

        # Strip internal params (matches WS handler)
        cache_request_id = params.pop("_cacheRequestId", None)
        positional_args = params.pop("_args", [])
        # A change the browser queued while offline (#4531). The queue belongs to
        # the page view: one aimed at a component or an embedded view is refused.
        offline = params.pop("_offline", None)
        if offline is not None and any(
            source.get(name) for source in (data, params) for name in ("view_id", "component_id")
        ):
            await self.transport.send_error("Event rejected")
            return

        # Embedded-child routing (ADR-022 Iter 2 Phase 2.1).
        #
        # Two transport-agnostic child-routing subsystems route the event AWAY
        # from the top-level view before the single-view path below runs (per
        # #1467 canon they are DISTINCT mechanisms with different wire frames):
        #
        #   1. ``view_id`` → a sticky-child LiveView (resolved via
        #      ``_get_all_child_views()``; emits a scoped ``embedded_update``).
        #   2. ``component_id`` → a LiveComponent (resolved via
        #      ``_components``; validates the handler against the COMPONENT and
        #      emits a full-HTML ``component_event`` frame; does NOT reassign
        #      the target view, per #1467).
        #
        # Both were ported from the WS ``_handle_event_inner`` subsystems, which
        # are gone: every transport (WebSocket and SSE alike) routes its events
        # here, so a component or sticky-child event over SSE takes the same
        # path as over a socket (#4087). A view with neither falls straight
        # through to the single-view path — the empty-registry no-op. Each
        # helper returns ``True`` when it fully handled the event (we return),
        # ``False`` to fall through.
        if await self._dispatch_sticky_child_event(
            data, event_name, params, positional_args, event_ref
        ):
            return
        if await self._dispatch_component_event(event_name, params, positional_args, event_ref):
            return

        # v0.7.0 dj_activity gate (ADR-022 Iter 2 Phase 2.3a, #1903). Verbatim
        # transport-agnostic port of the WS ``_handle_event_inner`` gate
        # (websocket.py:3254-3273): if the event was triggered inside a HIDDEN
        # (non-eager) ``{% dj_activity %}`` region, queue it per-activity and send
        # a no-op so the client's loading state clears — the event replays when
        # the panel is next shown (drained by ``_flush_deferred_activity_events``
        # below). The view methods (``is_activity_visible`` / ``_is_activity_eager``
        # / ``_queue_deferred_activity_event``) are the SAME transport-agnostic
        # ActivityMixin API the WS path uses; only the send shape differs (the
        # runtime's self-describing noop vs the WS ``_send_noop``). SSE views with
        # no ``{% dj_activity %}`` region carry no ``_activity`` marker, so the
        # whole block is a no-op for them (parity-improving but zero-cost when
        # unused). Routes LIVE for SSE today (events run through this path since
        # Iter 1, #1887); WS stays on its bespoke gate until Phase 2.3b.
        _activity_name = params.pop("_activity", None)
        if (
            _activity_name
            and hasattr(view, "is_activity_visible")
            and not view.is_activity_visible(_activity_name)
            and not view._is_activity_eager(_activity_name)
        ):
            logger.debug(
                "[djust] Runtime event %r on hidden activity %r — deferring",
                sanitize_for_log(event_name or ""),
                sanitize_for_log(_activity_name),
            )
            # Queued WITHOUT permission/rate-limit check (by design: per-handler
            # auth runs on dispatch via the lock-free re-dispatcher
            # ``_dispatch_single_event``). Per-activity cap bounds memory.
            view._queue_deferred_activity_event(_activity_name, event_name, params, event_ref)
            # No-op so the client clears its loading state. Mirrors the runtime's
            # skip-render noop shape (type/source/event_name/ref) so the client
            # can match the ack to its pending event (#560 sequencing).
            noop_msg: Dict[str, Any] = {
                "source": "event",
                "event_name": event_name,
            }
            if event_ref is not None:
                noop_msg["ref"] = event_ref
            await self._send_render(noop_msg)
            return

        # Security
        handler = await _validate_event_security(
            self.transport, event_name, view, self._rate_limiter
        )
        if handler is None:
            return

        # Parameter validation
        coerce = get_handler_coerce_setting(handler)
        validation = await avalidate_handler_params(
            handler, params, event_name, coerce=coerce, positional_args=positional_args
        )
        if not validation["valid"]:
            logger.error(
                "Runtime: parameter validation failed: %s",
                sanitize_for_log(validation["error"]),
            )
            await self.transport.send_error(
                validation["error"],
                validation_details={
                    "expected_params": validation["expected"],
                    "provided_params": validation["provided"],
                    "missing_params": validation.get("missing", []),
                    "field_errors": validation.get("field_errors", {}),
                    "type_errors": validation["type_errors"],
                },
            )
            return

        coerced_params = validation.get("coerced_params", params)
        call_args, call_kwargs = validated_call_arguments(validation)

        # A repeated ``@cache`` call puts the kept result back instead (#4501).
        plain_handler = handler
        handler = cached(view, handler, call_args, call_kwargs)
        if offline is not None:
            from .pwa.offline_queue import replayed

            handler = replayed(view, handler, event_name, offline, plain_handler)

        # Snapshot pre-handler assigns for change detection.
        from .websocket import _compute_changed_keys, _resolve_skip_render, _snapshot_assigns

        # Identity snapshot for the #700 push_commands-only auto-skip below:
        # {attr: id(value)} over the public assigns. Immune to the deep-copy
        # sentinel false-positives _snapshot_assigns can produce for non-copyable
        # public attrs (querysets, file handles), so a handler that only calls
        # push_event()/push_commands() without touching real state is detected as
        # a true no-op (mirrors WS handle_event websocket.py:3551-3556).
        _fw_attrs: frozenset[str] = getattr(view, "_framework_attrs", frozenset())
        from djust._internal.state import snapshot_reuse as _snapshot_reuse

        pre_assigns: Optional[Dict[str, Any]]
        pre_identity: Optional[Dict[str, int]]
        _pre_box: Dict[str, Any] = {}
        from .worker_pool import offload_enabled

        if offload_enabled() and not inspect.iscoroutinefunction(handler):
            # Worker pool on (#3074): take both snapshots on the session's
            # thread, in the SAME hop as the sync handler, instead of on the
            # event loop before it. The render lock is held across both, so
            # nothing can change the view between the snapshot and the call.
            _inner_handler = handler

            def handler(*args: Any, **kwargs: Any) -> Any:  # noqa: F811
                _pre_box["assigns"] = _snapshot_reuse.pre_snapshot(view, _snapshot_assigns)
                _pre_box["identity"] = {
                    k: id(v) for k, v in view.__dict__.items() if k not in _fw_attrs
                }
                # This wrapper is not bound, so ``_call_handler`` cannot see the
                # view: attribute the handler's statements here (#4112).
                with writes_by(view):
                    return _inner_handler(*args, **kwargs)

            pre_assigns = pre_identity = None
        else:
            pre_assigns = _snapshot_reuse.pre_snapshot(view, _snapshot_assigns)
            pre_identity = {k: id(v) for k, v in view.__dict__.items() if k not in _fw_attrs}

        # Call handler. On a raise, send the error frame and return early.
        _handler_start = time.perf_counter()
        try:
            await _call_handler(handler, call_kwargs or None, positional_args=call_args)
            restrict_diagnostics(view)
        except Exception as exc:
            restrict_diagnostics(view)
            response = handle_exception(
                exc,
                error_type="event",
                event_name=event_name,
                view_class=view.__class__.__name__,
                logger=logger,
                log_message=f"Error in handler {view.__class__.__name__}.{sanitize_for_log(event_name)}()",
            )
            _abandon_failed_turn(view, _handler_start)
            await self.transport.send(response)
            return
        if _pre_box:
            pre_assigns = _pre_box["assigns"]
            pre_identity = _pre_box["identity"]
        if pre_assigns is None or pre_identity is None:
            # Unreachable: the offloaded wrapper always snapshots before it
            # calls the handler, and a raising handler returned above.
            raise RuntimeError("pre-event snapshot missing")

        # Per-handler percentile telemetry (#1907, THE FLIP). The WS bespoke
        # view-path recorded ``record_handler_timing`` right after a SUCCESSFUL
        # handler call (websocket.py:3645) — a raising handler returns early above
        # before this point, matching the WS path where the record line is
        # unreachable on a raise. Folded behind ``on_handler_timing`` so it stays
        # WS-scoped (SSE no-op). Called defensively (mirroring the existing
        # ``on_view_mounted`` hook call) so a partial test
        # transport without the hook is a no-op. Best-effort by hook contract.
        on_handler_timing = getattr(self.transport, "on_handler_timing", None)
        if on_handler_timing is not None:
            on_handler_timing(
                view,
                event_name,
                (time.perf_counter() - _handler_start) * 1000.0,
            )

        # Waiter notification (ADR-002 Phase 1b): resolve any pending
        # wait_for_event waiters on the view whose event_name matches. Runs AFTER
        # the handler so new waiters created during this call aren't self-notified.
        # Transport-agnostic; mirrors WS handle_event websocket.py:3608-3616 (and
        # the deferred-event path at websocket.py:1478-1482). No-op when the view
        # has no pending waiters. Best-effort: a waiter-callback failure must never
        # break the event turn (matches WS posture).
        self._notify_waiters_safely(
            view,
            event_name,
            coerced_params or {},
            log_message="Waiter notification for %r failed: %s",
            log_args=(event_name,),
        )

        # The view commits its declared state before the frame goes out (E3).
        target_view = self.view_instance
        # #4107: the post-event snapshot, taken before the commit so the save
        # can tell from it whether any saved attribute changed (and walk
        # nothing when none did). It is the snapshot the render decision below
        # needs anyway: the commit and the client snapshot between here and
        # there do not change the view's state. Off with the shortcut, the
        # snapshot is taken where it always was.
        early_post_assigns: Optional[Dict[str, Any]] = None
        # The post snapshot this turn keeps for the next event's pre snapshot
        # (``_snapshot_reuse``), with the objects it was taken from.
        post_assigns: Optional[Dict[str, Any]] = None
        kept_objects: Optional[Dict[str, Any]] = None
        if (
            _per_turn.on("unchanged_save_skip")
            and target_view is view
            and pre_assigns is not None
            and not getattr(view, "_force_full_html", False)
        ):
            early_post_assigns = _snapshot_assigns(view)
            kept_objects = _snapshot_reuse.covered_objects(view, early_post_assigns)
            view.__dict__["_djust_auto_changed"] = _compute_changed_keys(
                pre_assigns, early_post_assigns
            )
        # A failed explicit save withholds the success frame (E3); the
        # child tree is saved on the render/noop branches below.
        try:
            committed = await self.commit_explicit_turn(target_view, source="event", children=False)
        finally:
            # This turn's answer only: a commit that never reached the
            # save must not leave it for a later turn's save to trust.
            view.__dict__["_djust_auto_changed"] = None
        if not committed:
            return

        snapshot_fields = await self._explicit_event_snapshot(view)

        # Auto-detect unchanged state. _resolve_skip_render owns the skip
        # decision (#2834) — it consumes an explicit ``_skip_render`` so a
        # stale True never leaks, and ``_force_full_html`` ALWAYS wins over
        # it (a handler that explicitly requested a forced full-HTML render
        # must not be silently dropped, the #1646 hatch-dropped class) — the
        # same resolution as the WS tick/server_push/db_notify paths. The
        # render branch consumes + resets the force flag (see
        # _render_and_send).
        skip_render = _resolve_skip_render(view)
        force_html = getattr(view, "_force_full_html", False)
        # The parent's assign snapshot does not include owned child state.
        # A handler can mutate a child without changing a parent declaration.
        has_explicit_children = bool(getattr(view, "_child_views", None))
        if not skip_render and not force_html:
            if early_post_assigns is not None:
                post_assigns = early_post_assigns
            else:
                post_assigns = _snapshot_assigns(view)
                kept_objects = _snapshot_reuse.covered_objects(view, post_assigns)
            if pre_assigns == post_assigns and not has_explicit_children and not rows_written(view):
                skip_render = True
            else:
                view._changed_keys = _compute_changed_keys(pre_assigns, post_assigns)

        # #700: push_commands-only handlers auto-skip the render. When push events
        # are pending and the *identity* of every public attr is unchanged, the
        # handler only emitted push commands (no state mutation) so a VDOM
        # re-render is wasted work (and can trigger morphdom recovery during
        # tours). Identity comparison sidesteps the assigns-snapshot
        # false-positives on non-copyable attrs. Mirrors WS handle_event
        # websocket.py:3867-3891. Guarded by force_html so an explicit
        # full-HTML request still renders.
        if not skip_render and not force_html:
            has_pending = getattr(view, "_has_pending", None)
            if callable(has_pending) and has_pending("push_event"):
                post_identity = {k: id(v) for k, v in view.__dict__.items() if k not in _fw_attrs}
                if pre_identity == post_identity and not has_explicit_children:
                    skip_render = True

        from djust._internal.transport.async_batch import AsyncBatch

        async_batch = AsyncBatch(view)
        has_async = bool(async_batch.token)

        if skip_render:
            if not await self._persist_explicit_children_after_event(view):
                return
            # (_skip_render was already consumed by _resolve_skip_render
            # above — it is the single owner of that reset, #2834.)
            # Legacy: drain ALL queued side-effects BEFORE the noop, matching the WS
            # bespoke skip-render path (websocket.py:3941 — ``await
            # self._flush_all_pending()`` then ``_send_noop``). #1907 THE FLIP:
            # the runtime skip-render branch previously only flushed push_events,
            # so a state-unchanging handler that queued navigation (e.g.
            # ``live_redirect()``) dropped its ``navigation`` frame on the WS path
            # once events routed here (caught by
            # ``test_live_redirect_from_state_unchanging_handler_emits_navigation_frame``).
            # ``_flush_all_pending`` is the single 8-queue drain (#1646) and
            # includes ``_flush_push_events``, so this also covers the push drain.
            # ref echo (#560) + source/event_name (#560 sequencing) on the noop
            # frame so the client can match the ack to its pending event (clear
            # _pendingEventRefs / stop the right loading state) and distinguish it
            # from out-of-band pushes. WS echoes ``ref`` on its noop
            # (_send_noop, websocket.py:776-781); ``source``/``event_name`` are a
            # runtime ADD (the WS noop omits them) for self-describing #560
            # sequencing — harmless extra fields the client tolerates.
            noop_msg = {
                "source": "event",
                "event_name": event_name,
            }
            if event_ref is not None:
                noop_msg["ref"] = event_ref
            if has_async:
                noop_msg["async_pending"] = True
            _take_form_reset(view, noop_msg)
            noop_msg.update(async_batch.fields())
            # The snapshot fields ride on the same frame: the client stores the
            # snapshot at receipt, before it applies the effects, so navigation
            # state is published before a queued redirect's before-navigate.
            noop_msg.update(snapshot_fields)
            # One frame: the acknowledgement and every queued effect (#3658).
            await self._send_render(noop_msg)
            self._keep_event_snapshot(view, post_assigns, kept_objects, has_async)
            # Dispatch background work UNCONDITIONALLY after the turn (matches WS
            # handle_event websocket.py:4235, NOT the legacy SSE which gated this
            # on has_async). The captured batch includes named and legacy work
            # (both task formats, as ``has_pending_async_work`` reads them since
            # #2963), and its token was advertised in the acknowledgement. An
            # empty batch is a no-op; it must not capture later unrelated
            # queued work. Converging onto the WS behavior here FIXES the legacy
            # SSE drop of ``start_async`` work (#1887 / #1646).
            self._dispatch_async_work(event_name, async_batch)
            # dj_activity flush (Phase 2.3a, #1903): a skip-render handler can
            # still flip an activity visible via set_activity_visible(); drain its
            # queue so deferred events for that panel arrive in the same
            # round-trip. Mirrors the WS flush placement after the async dispatch
            # (websocket.py:4283-4294). Safe + no-op when no activities exist.
            await self._flush_deferred_activity_events()
            return

        # Render — scoped to one bound component when that is all that
        # changed (ADR-032 D1/D5); ``_render_and_send`` checks the other gates.
        await self._render_and_send(
            event_name=event_name,
            cache_request_id=cache_request_id,
            has_async=has_async,
            async_batch=async_batch,
            force_html=force_html,
            event_ref=event_ref,
            scoped_component=_scoped_component_for(view, getattr(view, "_changed_keys", None)),
            snapshot_fields=snapshot_fields,
        )
        self._keep_event_snapshot(view, post_assigns, kept_objects, has_async)

        # Dispatch background work UNCONDITIONALLY after the render (WS parity,
        # websocket.py:4235): start_async / @background callbacks run off-thread
        # and stream their re-rendered result via the transport when ready.
        self._dispatch_async_work(event_name, async_batch)

        # dj_activity flush (Phase 2.3a, #1903): if this handler flipped any
        # activity visible, drain its deferred-event queue now so in-flight events
        # for that panel are delivered in-order in the SAME round-trip. The flush
        # is async + awaited inline (websocket.py:4290-4294). Safe to call even
        # when no activities exist (the flush early-returns on an empty queue).
        await self._flush_deferred_activity_events()

        logger.debug(
            "Runtime: event '%s' handled in %.1fms",
            sanitize_for_log(event_name),
            (time.perf_counter() - start_time) * 1000,
        )

    # ------------------------------------------------------------------ #
    # URL-change dispatch (shared between WS and SSE in this PR)
    # ------------------------------------------------------------------ #

    async def dispatch_url_change(self, data: Dict[str, Any]) -> None:
        """Handle a URL change frame (popstate or dj-patch click): a ``params`` turn.

        Calls ``handle_params(params, uri)`` then re-renders + sends patches,
        inside the turn-middleware chain (ADR-044). The WebSocket and SSE
        transports both reach it through ``dispatch_message``.

        Wrapped in the tenant context (Finding #6) so handle_params + the
        object-permission re-check + render see the correct tenant.
        """
        view = self.view_instance
        if view is None:
            await self.transport.send_error("View not mounted")
            return
        params = data.get("params")
        await run_turn(
            Turn(
                "params",
                self.turn_transport,
                source="url_change",
                view=view,
                params=MappingProxyType(params) if isinstance(params, dict) else None,
                scope=self.scope,
                session_id=self._turn_session_id(),
                port=self,
            ),
            lambda turn: self._dispatch_url_change_turn(view, data),
        )

    async def _dispatch_url_change_turn(self, view: Any, data: Dict[str, Any]) -> None:
        """The body of a ``params`` turn (see :meth:`dispatch_url_change`)."""
        # URL renders participate in the same mutation order as events and
        # background results. Otherwise their HTML and owner contracts can
        # describe different turns. Navigation may replace the owner while
        # this task waits for the borrowed transport lock.
        # A route change mutates declared state with no inbound event
        # request: authorize it fresh, like background turns (ADR-038 D-l).
        explicit_lock = self._explicit_event_lock
        async with explicit_lock, self.transport.event_context(view):
            if self.view_instance is not view:
                await self.transport.send_error("View changed. Please reload the page.")
                return
            with _tenant_context(getattr(view, "_tenant", None)):
                try:
                    await self.authorize_explicit_turn(view)
                except Exception:  # noqa: BLE001 — no auth provider values
                    if self.view_instance is view:
                        await self.deny_explicit_turn()
                    return
                try:
                    await self._dispatch_url_change_inner(data)
                finally:
                    view.__dict__.pop("_djust_event_request", None)

    async def _dispatch_url_change_inner(self, data: Dict[str, Any]) -> None:
        """URL-change body (see :meth:`dispatch_url_change` for the tenant wrapper)."""
        if not self.view_instance:
            await self.transport.send_error("View not mounted")
            return

        params = data.get("params", {})
        uri = data.get("uri", "")

        # #3125: a view whose object the route selects (ADR-035) never runs
        # handle_params for a URL naming another record; it remounts there, so
        # the object is resolved and authorized for the URL the user sees.
        route_changed = getattr(self.view_instance, "_djust_route_changed", None)
        if callable(route_changed) and isinstance(uri, str) and uri and route_changed(uri):
            from .mixins.navigation import same_origin_target

            self.view_instance.live_redirect(same_origin_target(uri), replace=True)
            await self._send_effects("url_change", kinds=("navigation",))
            return

        try:
            await run_handle_params(self.view_instance, params, uri)

            # Object-permission re-check (ADR-017) after the client-supplied URL
            # params may have changed the access-determining state. Without this,
            # url_change navigates to a denied object and re-renders it
            # (finding #10). No-op for views that don't override get_object.
            from django.core.exceptions import PermissionDenied

            from .auth.core import enforce_object_permission

            # The turn re-checks against its freshly authorized request, never
            # the mount-time one.
            permission_request = getattr(
                self.view_instance,
                "_djust_event_request",
                getattr(self.view_instance, "request", None),
            )
            try:
                await sync_to_async(enforce_object_permission)(
                    self.view_instance, permission_request
                )
            except PermissionDenied:
                await self.transport.send_error(
                    "Access denied for this object.", code="permission_denied"
                )
                return

            # Declared server state changed by handle_params is saved before
            # the render frame; a failed save withholds it (ADR-038 E3).
            if not await self.commit_explicit_turn(self.view_instance, source="url_change"):
                return

            if hasattr(self.view_instance, "_sync_state_to_rust"):
                await sync_to_async(self.view_instance._sync_state_to_rust)()

            html, patches, version = await sync_to_async(self.view_instance.render_with_diff)()

            # Allow views to force full HTML by setting _force_full_html = True.
            # set_changed_keys()'s RENDER_REQUESTED is consumed but keeps the
            # diff (#4286).
            if getattr(self.view_instance, "_force_full_html", False):
                from .mixins.rust_bridge import full_html_requested

                if full_html_requested(self.view_instance):
                    patches = None
                self.view_instance._force_full_html = False

            # Stamp the transport's client-checked wire version (#1858, the #1788
            # parallel-path twin). On WS this is the consumer-owned monotonic counter
            # + recovery arming (so the url_change frame stays in sequence with the
            # mount baseline and a later request_html serves the matching version);
            # on SSE this returns the Rust ``version`` unchanged. ``html`` is the RAW
            # pre-strip render — pass it BEFORE strip/extract so WS arms recovery with
            # the full pre-strip HTML (see LiveViewConsumer._next_version_armed).
            wire_version = self.transport.next_client_version(html, version)

            if patches is not None:
                if isinstance(patches, str):
                    patches = fast_json_loads(patches)
                msg: Dict[str, Any] = {
                    "patches": patches,
                    "version": wire_version,
                    "event_name": "url_change",
                }
                await self._send_render_frame(msg)
            else:
                if hasattr(self.view_instance, "_strip_comments_and_whitespace"):
                    html = await sync_to_async(self.view_instance._strip_comments_and_whitespace)(
                        html
                    )
                if hasattr(self.view_instance, "_extract_liveview_content"):
                    html = await sync_to_async(self.view_instance._extract_liveview_content)(html)
                msg = {
                    "html": html,
                    "version": wire_version,
                    "event_name": "url_change",
                }
                await self._send_render_frame(msg)

            # The frame above carried every effect handle_params() queued; this
            # sends what could not ride it (a refused contract manifest).
            await self._flush_all_pending("url_change")
            # start_async()/assign_async() work handle_params() queued runs
            # after the frame, as it does on the mount and event paths;
            # without this a Back/Forward read never happened.
            self._dispatch_async_work(None)
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="event",
                event_name="url_change",
                logger=logger,
                log_message="Error in handle_params()",
            )
            await self.transport.send(response)

    # ------------------------------------------------------------------ #
    # Shared helpers
    # ------------------------------------------------------------------ #

    def _instantiate_view(self, view_path: str) -> Optional[Any]:
        """Import + instantiate the LiveView class. On failure, STASHES the error
        frame on ``self._instantiate_error_frame`` (sent by ``dispatch_mount``) and
        returns ``None``. Override-friendly for tests.

        #1919 (THE MOUNT FLIP): this previously fire-and-forgot the error send via
        ``asyncio.ensure_future`` (it is a sync method and cannot await). Under the
        ``mount_batch`` collector (``_mount_one`` swaps ``send_json`` per view), a
        deferred send from a FAILED view leaked into the NEXT view's collector — a
        bad view's error frame surfaced in a survivor's ``captured[]`` and flipped
        the survivor to ``failed[]``. Stashing the frame and letting the async
        ``dispatch_mount`` AWAIT it (mirroring the bespoke ``_mount_page``, which
        ``await self.send_json(...)``-ed the error inline) keeps the send inside the
        correct ``_mount_one`` window — no cross-entry contamination.
        """
        self._instantiate_error_frame = None

        # Security (F22 — unsafe reflection / arbitrary module import): resolve
        # through the single shared resolver (shape-check → allowlist-before-
        # import → import_module + vars() PEP 562-safe lookup → LiveView subclass
        # check). Fail-closed; defense in depth even if a caller forgot to gate.
        # Shared with the WebSocket/SSE paths (#1646). See djust.security.mount.
        from .security.mount import resolve_view_class

        resolution = resolve_view_class(view_path)
        if not resolution:
            logger.error(
                "Failed to load view %s: %s", sanitize_for_log(view_path), resolution.detail
            )
            self._instantiate_error_frame = {
                "type": "error",
                "error": _safe_error(resolution.detail, resolution.generic),
            }
            return None
        view_class = resolution.view_class
        if view_class is None:  # pragma: no cover — truthy resolution => view_class set
            # ViewResolution.__bool__ is `view_class is not None`, so a truthy
            # `resolution` (checked above) guarantees this; the guard narrows
            # Optional[type] for the type checker and is behavior-equivalent.
            return None

        try:
            return view_class()
        except Exception as exc:
            # No instance exists yet: the class owns the policy (ADR-038 D-a).
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=view_path,
                logger=logger,
                log_message=f"Failed to instantiate {view_path}",
                expose_details=_diagnostics_policy_allows(view_class),
            )
            self._instantiate_error_frame = response
            return None

    async def _build_request(self, *, page_url: str, params: Dict[str, Any]) -> Any:
        """Build a Django request representing the mount target page.

        If the transport carries a REAL request (SSE — the HTTP request that
        established the stream, with its authenticated ``request.user`` /
        session / cookies), use it directly: auth + object-perm read off it, so
        synthesizing a userless ``RequestFactory`` request would deny every
        authenticated SSE view (#1887, ADR-022 Iter 1). Otherwise (WS) we
        synthesize one via RequestFactory, propagating the authenticated user +
        session + validated host from ``self.scope``.
        """
        # getattr-guarded so duck-typed test transport fakes that predate this
        # Protocol method fall through to the synthesized request (the WS shape).
        build_request = getattr(self.transport, "build_request", None)
        transport_request = build_request() if build_request is not None else None
        from .security.csrf import abind_csrf_cookie  # noqa: PLC0415

        if transport_request is not None:
            # #2998: normally a no-op — CsrfViewMiddleware already bound the real
            # SSE stream request. Binds it when the middleware did not run.
            await abind_csrf_cookie(transport_request)
            return transport_request

        from django.test import RequestFactory
        from urllib.parse import urlencode

        from .security.mount import validate_mount_url

        # F23 (#1819 / #1646): validate defensively here too, so the request is
        # never built from a traversed URL even if a future caller reaches
        # _build_request without going through dispatch_mount's validation.
        page_url = validate_mount_url(page_url)
        factory = RequestFactory()
        query_string = urlencode(params, doseq=True) if params else ""
        path_with_query = f"{page_url}?{query_string}" if query_string else page_url

        # Finding #26: propagate the validated client Host (and TLS scheme) into
        # the reconstructed request so host/subdomain TenantResolvers resolve the
        # SAME tenant the WS mount and the HTTP (SSR) path resolve. Without
        # HTTP_HOST the request defaults to RequestFactory's "testserver",
        # misresolving the tenant to None on runtime-rebuilt requests (url_change
        # etc.). Sourced from ``self.scope`` (set for WS-backed runtimes), routed
        # through the SAME shared helper the WS _mount_page path uses
        # (``websocket.validated_host_from_scope``) so the two reconstructed-
        # request paths cannot drift (#1646). SSE-backed runtimes have
        # ``scope=None`` and use the real HTTP request, so they are unaffected.
        from .websocket import validated_host_from_scope

        host, is_secure = validated_host_from_scope(self.scope)
        request_extra: Dict[str, Any] = {}
        if host:
            request_extra["HTTP_HOST"] = host
        if is_secure:
            request_extra["secure"] = True
            request_extra["HTTP_X_FORWARDED_PROTO"] = "https"
        request = factory.get(path_with_query, **request_extra)

        # Wire session if available from WS scope
        try:
            from .utils import build_session_for_request, presented_session_key  # noqa: PLC0415

            # The key the browser presented, even when the connect-time read of
            # a vanished session cleared the scope's copy (#4102).
            session_key = presented_session_key(self.scope)
            # Honours settings.SESSION_ENGINE (#2210). Hardcoding the DB store
            # here handed a cache-backed project an empty session — or, if it
            # never ran the sessions migration, an OperationalError on first
            # read.
            session = build_session_for_request(session_key)
            if session is not None:
                request.session = session
        except Exception:
            # Session backend not configured — leave request.session unset.
            pass

        if self.scope and "user" in self.scope:
            request.user = self.scope["user"]

        await sync_to_async(self._attach_socket_tenant)(request)
        # #2998: bind the browser's CSRF cookie so {% csrf_token %} rendered
        # over the socket matches it. After the session, for CSRF_USE_SESSIONS.
        await abind_csrf_cookie(request, self.scope)
        return request

    def _attach_socket_tenant(self, request: Any) -> None:  # noqa: dead-method-allowed (passed to sync_to_async)
        """Resolve the tenant for a synthesized socket request, as HTTP does.

        ``TenantMiddleware`` sets ``request.tenant`` on every HTTP request when
        tenancy is configured; the request synthesized for a WebSocket mount
        never had one. Explicit request binding refuses a configured tenancy
        that silently disappears, so explicit WebSocket mounts failed in every
        tenant-configured project. The resolver sees the handshake's headers
        on a probe copy, so header-based resolution works while the request's
        own ``META`` stays exactly as before. A resolver failure leaves
        ``tenant`` unset, which explicit binding refuses (fail closed).
        """
        from copy import copy

        from .config import tenancy_configured, tenant_required_by_settings

        if not tenancy_configured():
            return
        probe = copy(request)
        probe.META = dict(request.META)
        for raw_name, raw_value in (self.scope or {}).get("headers", ()) or ():
            name = raw_name.decode("latin-1").upper().replace("-", "_")
            if name in {"COOKIE", "HOST", "AUTHORIZATION"}:
                continue
            probe.META.setdefault("HTTP_" + name, raw_value.decode("latin-1"))
        try:
            from .tenants.resolvers import get_tenant_resolver

            resolved = get_tenant_resolver().resolve(probe)
        except Exception:  # noqa: BLE001 — unresolved tenancy stays visibly unresolved
            logger.warning("Socket tenant resolution failed")
            return
        if resolved is None and tenant_required_by_settings():
            # Required tenancy that resolves to nothing stays unset, so explicit
            # binding refuses it instead of reading it as "no tenant".
            return
        request.tenant = resolved

    async def _refused_view(self, reason: str, to: Optional[str] = None) -> bool:
        """A view beside the page view is refused: tell its container, not the page (#3252).

        Returns True when the view is one of those and the ``view_refused``
        frame went out; the caller then skips the page-level refusal (an error
        frame, or a ``navigate`` that would send the whole page to the login
        page). False for the page view.
        """
        send = getattr(self.transport, "send_view_refusal", None)
        if send is None:
            return False
        return bool(await send(reason, to))

    async def _check_auth(self, request: Any) -> Optional[bool]:
        """Run the shared pre-mount security sequence. Returns:
        - ``None`` if mount may proceed.
        - Truthy value if blocked (and a navigate/error/mount-error frame was sent).

        Routes through ``djust.auth.core.run_pre_mount_auth`` so the auth call,
        the ``_ensure_tenant`` resolve, the tenant ContextVar bind, and the
        "skip tenant on auth denial" rule are single-sourced with the WS + SSE
        mount paths (#1646 / #1853) — a future edit cannot reorder the steps or
        drop one on this path. The runtime-specific verdict→frame mapping stays
        here:

        * auth ``PermissionDenied`` (raised inside the helper) →
          ``{"type": "error", ...}`` (then abort) — matches the legacy auth
          inner-try.
        * auth redirect URL (returned by the helper) → ``{"type": "navigate", ...}``
          (then abort) — matches the legacy redirect branch.
        * any OTHER exception (a tenant-resolution failure such as ``Http404``
          from ``_ensure_tenant``, or a buggy custom ``check_permissions`` hook
          raising a non-``PermissionDenied``) → the ``handle_exception``
          mount-error envelope (then abort, fail-closed). This consolidates the
          legacy split — the dedicated tenant try/except that used to live in
          ``dispatch_mount`` AND the auth ``except Exception`` — into one
          fail-closed envelope, matching the WebSocket mount path which already
          aborts on any non-auth-verdict exception during this sequence.
        """
        from .auth import arun_pre_mount_auth, run_pre_mount_auth
        from .auth.core import has_async_check_permissions
        from django.core.exceptions import PermissionDenied

        auth_view = self.view_instance
        details_allowed = _diagnostics_policy_allows(auth_view)
        try:
            if has_async_check_permissions(auth_view):
                # ``async def check_permissions``: awaited on the event loop, in
                # this turn's context, never on the shared sync thread.
                redirect_url = await arun_pre_mount_auth(auth_view, request)
            else:
                redirect_url = await sync_to_async(run_pre_mount_auth)(auth_view, request)
        except PermissionDenied:
            if not await self._refused_view("permission_denied"):
                await self.transport.send(
                    {"type": "error", "error": "Permission denied", "code": "permission_denied"}
                )
            # ADR-022 Iter 3 Phase 3.3a (#1917, Finding E): the runtime already
            # sent the verdict frame; finalize_mount_auth adds ONLY the
            # transport-level close (WS close(4403) — unconditional for a
            # permission denial, matching websocket.py:2345; SSE no-op). It does
            # NOT re-send the frame. getattr-guarded for duck-typed fakes.
            await self._finalize_mount_auth("permission_denied")
            return True
        except Exception as exc:  # noqa: BLE001 — fail-closed (tenant / auth-hook error)
            response = handle_exception(
                exc,
                error_type="mount",
                view_class=self.view_instance.__class__.__name__,
                logger=logger,
                log_message="Error in pre-mount security sequence for %s"
                % sanitize_for_log(self.view_instance.__class__.__name__),
                expose_details=details_allowed and _diagnostics_policy_allows(auth_view),
            )
            await self.transport.send(response)
            # No close: the WS bespoke path lets a non-auth-verdict exception
            # (tenant Http404 / buggy custom check_permissions) flow to the outer
            # mount-error envelope WITHOUT a socket close (websocket.py:2305-2313).
            # finalize_mount_auth is NOT called here — parity with WS.
            return True

        if redirect_url:
            if not await self._refused_view("login_required", redirect_url):
                await self._send_navigate(redirect_url)
            # Finding E: the redirect verdict gates the WS close on
            # ``not _mounting_in_batch`` (#291 / #1780) — a batched login-required
            # view reports as ``navigate[]`` and closing would kill sibling mounts.
            # finalize_mount_auth applies that gated close (SSE no-op).
            await self._finalize_mount_auth("redirect")
            return True

        return None

    async def _fail_mount(self, view_instance: Any, exc: BaseException, response: Any) -> None:
        """End a mount that raised after the view was admitted: nothing stays mounted.

        ``mount()`` is where an application checks what the user may see, so
        an exception there (``PermissionDenied``, ``Http404``, any other), in
        the state restore, ``handle_params()``, ``connected()`` or the first
        render refuses the view. ``PermissionDenied`` is answered as the
        pre-mount auth check answers it: a ``permission_denied`` error (a
        ``view_refused`` frame for a view beside the page) and the transport's
        refusal close (WebSocket 4403, not inside a ``mount_batch``). Any other
        exception keeps its error frame. Either way the transport undoes what
        the mount set up (``on_mount_failed``: tick task, channel groups,
        presence), the view is released and ``view_instance`` is cleared, so a
        later frame finds no mounted view.
        """
        from django.core.exceptions import PermissionDenied

        denied = isinstance(exc, PermissionDenied)
        if denied:
            if not await self._refused_view("permission_denied"):
                await self.transport.send(
                    {"type": "error", "error": "Permission denied", "code": "permission_denied"}
                )
        else:
            await self.transport.send(response)
        await self._on_mount_failed(view_instance)
        if denied:
            await self._finalize_mount_auth("permission_denied")
        if self.view_instance is view_instance:
            self.view_instance = None
        await _release_failed_view(view_instance)

    async def _on_mount_failed(self, view_instance: Any) -> None:
        """Tell the transport that a mount it already set up has failed (#3027).

        ``on_view_mounted`` runs before ``mount()``: on WS it starts the view's
        tick task. When ``mount()``, ``handle_params()`` or the
        initial render then raises, the error frame goes out but the
        half-mounted view stays on the runtime (later frames on the socket
        still see it, unchanged here), and the tick kept calling
        ``handle_tick`` on it every beat. ``on_mount_failed`` stops that work.
        getattr-guarded like the other mount hooks, so a transport without it
        (SSE has no tick) and duck-typed test fakes are unaffected. Never
        raises: a cleanup failure must not replace the error frame already
        sent.
        """
        hook = getattr(self.transport, "on_mount_failed", None)
        if hook is None:
            return
        try:
            result = hook(view_instance)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 — cleanup after an error already reported
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger, (view_instance,), exc, "on_mount_failed hook raised", traceback=True
            )

    async def _finalize_mount_auth(self, verdict: str) -> None:
        """Apply the transport-level finalization of a blocking mount-auth verdict.

        ADR-022 Iter 3 Phase 3.3a (#1917, Finding E). The runtime's auth-block
        paths (``_check_auth`` / the ``run_on_mount_hooks`` redirect in
        ``dispatch_mount``) ALREADY send the verdict frame + clear
        ``view_instance``; this adds ONLY the transport-level close
        (``WSConsumerTransport.finalize_mount_auth`` → ``close(4403)``, gated on
        ``not mounting_in_batch`` for the redirect verdicts). SSE is a no-op.
        getattr-guarded so duck-typed test transport fakes (and the
        default-bearing Protocol) keep working.
        """
        finalize = getattr(self.transport, "finalize_mount_auth", None)
        if finalize is not None:
            await finalize(self.view_instance, verdict)

    def _resolve_url_kwargs(self, page_url: str) -> Dict[str, Any]:
        """Resolve URL-pattern kwargs (e.g. ``pk``, ``slug``) from
        ``page_url``. Returns ``{}`` for unresolvable paths so callers can
        unconditionally ``mount_kwargs.update(...)``.

        ``unquote`` first, and that is load-bearing. ``page_url`` is the
        browser's ``location.pathname``, which is percent-encoded, but
        ``django.urls.resolve`` expects a path that has ALREADY been decoded —
        Django decodes ``request.path`` before it ever reaches the resolver, so
        the two are not interchangeable. Resolving the raw form hands a view the
        encoded value: a category named "Core UI" arrives as ``"Core%20UI"``,
        misses its own lookup, and the page renders fine over HTTP while its
        WebSocket mount dies with ``Http404`` — so the page is visible and
        inert. Any kwarg with a space, a slash or a non-ASCII character is
        affected; ``unquote`` is idempotent for the ones that are not.
        """
        try:
            from django.urls import resolve

            match = resolve(unquote(page_url))
            return dict(match.kwargs) if match.kwargs else {}
        except Exception:
            return {}

    def _own_route_kwargs(self, view_instance: Any, page_url: str) -> Optional[Dict[str, Any]]:
        """``page_url``'s resolved kwargs if that route serves this view class.

        ``None`` when the URL does not resolve, or resolves to another view: the
        client names both the view and the URL, so a URL routed elsewhere must
        not select this view's object.
        """
        from .mixins.navigation import own_route_kwargs

        return own_route_kwargs(view_instance, page_url)

    #: Decorator keys the client rate-limit gate consumes (#2656). Kept
    #: narrow on purpose — the mount frame ships only what a client module
    #: actually reads, so a new metadata-only decorator cannot silently
    #: start costing every mount bytes it has no consumer for.
    _CLIENT_RATE_LIMIT_KEYS = ("debounce", "throttle")

    def _extract_handler_config(
        self,
        view_instance: Any,
        metadata: Optional[List[Tuple[str, Dict[str, Any]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Extract @debounce / @throttle metadata from the view's handlers.

        Sole live copy after the mount flip (#1919/#1920). ``metadata`` is a
        ``_public_decorator_metadata`` scan the caller already ran (#4299);
        without it the view is scanned here. Ships on the mount frame as
        ``handler_config`` and is consumed by ``setHandlerConfig`` in
        ``static/djust/src/05-handler-rate-limit.ts`` (#2656).
        """
        try:
            if metadata is None:
                metadata = _public_decorator_metadata(view_instance)
            handler_config: Dict[str, Any] = {}
            for attr_name, decorators in metadata:
                entry = {
                    key: decorators[key]
                    for key in self._CLIENT_RATE_LIMIT_KEYS
                    if decorators.get(key)
                }
                if entry:
                    handler_config[attr_name] = entry
            return handler_config or None
        except Exception:
            return None

    def _extract_optimistic_rules(self, view_instance: Any) -> Dict[str, Any]:
        """Extract optimistic UI rules from descriptor components (DEP-002).

        Ported to the runtime for ADR-022 Iter 3 Phase 3.0 so the converged
        mount frame carries the optimistic-UI rules. Sole live copy after the
        mount flip (#1919/#1920): the bespoke ``LiveViewConsumer`` twin was
        removed as dead code in #1921. Only components with
        ``Meta.tier == "optimistic"`` contribute a rule; the first event wins
        (the ``event not in rules`` guard).
        """
        if not view_instance:
            return {}

        descriptors = getattr(type(view_instance), "_component_descriptors", None)
        if not descriptors:
            return {}

        rules: Dict[str, Any] = {}
        for _name, descriptor in descriptors.items():
            meta = getattr(type(descriptor), "Meta", None)
            if meta is None:
                continue
            tier = getattr(meta, "tier", "server")
            if tier != "optimistic":
                continue
            event = getattr(meta, "event", None)
            rule = getattr(meta, "optimistic_rule", None)
            if event and rule and event not in rules:
                rules[event] = rule
        return rules

    async def _explicit_event_snapshot(self, view: Any) -> Dict[str, Any]:
        """Refresh only declared client persistence after an authorized turn.

        Null explicitly invalidates a previously cached token. A view beside
        the page view gets no fields, not a fallback to the last successfully
        captured state. Called for the root view only, after a committed foreground event or a
        committed server-originated turn (background result, tick, push,
        NOTIFY), while the turn's authorized request is still attached. Never
        for child-view rendering: the client stores tokens for the primary view.
        """
        from django.conf import settings

        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.sessions import request_binding
        from djust._internal.exposure.snapshots import snapshot_codec

        if getattr(view, "_djust_slot_target", None):
            return {}  # a view beside the page view mints none (#3252)
        fields: Dict[str, Any] = {
            "view": view._djust_mount_view_path,
            "state_snapshot_signed": None,
        }
        from djust._internal.state.automatic_state import turn_serial

        serial = turn_serial(view)
        if serial is not None:
            # #4164 item 1: the turn serial of the state this frame shows; the
            # page sends it back when it reconnects.
            fields["state_serial"] = serial
        # Read once: only the commit that ran in THIS turn may vouch for it.
        verified, self._explicit_binding_verified = self._explicit_binding_verified, None
        request = getattr(view, "_djust_event_request", None)
        if not _per_turn.on("snapshot_single_hop"):
            try:
                if request is None or (
                    await sync_to_async(request_binding)(request) != self._explicit_mount_binding
                ):
                    raise ExposureError("Explicit snapshot requires unchanged authorized identity")
                if getattr(settings, "DJUST_STATE_SNAPSHOT_ENABLED", True):
                    codec = await sync_to_async(snapshot_codec)(view, request)
                    if codec is not None:
                        fields["state_snapshot_signed"] = await sync_to_async(codec.capture)(view)
            except Exception:
                # Factories and codec errors may contain secrets. Never stringify
                # them or fall back to reflective state.
                logger.warning("Explicit event snapshot unavailable; cached snapshot invalidated")
            return fields

        # No client-persisted field means no token can be minted: the answer is
        # the invalidation above whatever the binding says, so the only thing
        # the binding check adds is its warning. The root save of this turn
        # checked the same request object a moment ago (``_save_explicit_root``);
        # when it did, that warning cannot fire and the thread hops are skipped
        # (#3997). Anything else takes the checked path below.
        if request is not None and verified is request and _mints_no_client_snapshot(view):
            return fields

        def capture() -> Optional[str]:
            # The binding check, the codec and the signature, in the order and
            # on the thread they always ran, in ONE hop instead of three.
            if request_binding(request) != self._explicit_mount_binding:
                raise ExposureError("Explicit snapshot requires unchanged authorized identity")
            if getattr(settings, "DJUST_STATE_SNAPSHOT_ENABLED", True):
                codec = snapshot_codec(view, request)
                if codec is not None:
                    token: str = codec.capture(view)
                    return token
            return None

        try:
            if request is None:
                raise ExposureError("Explicit snapshot requires unchanged authorized identity")
            fields["state_snapshot_signed"] = await sync_to_async(capture)()
        except Exception:
            # Factories and codec errors may contain secrets. Never stringify
            # them or fall back to reflective state.
            logger.warning("Explicit event snapshot unavailable; cached snapshot invalidated")
        return fields

    async def authorize_explicit_turn(self, view: Any) -> Any:
        """Fresh authority for an explicit turn with no inbound event request.

        Background completion, ``url_change`` and server-originated consumer
        turns carry no current POST. Like the child background path, reload
        the supported server session and Django auth instead of trusting the
        mount's principal (ADR-038 D-k/D-l), then rerun object permission. The
        authorized request is stashed where :meth:`commit_explicit_turn` reads
        it; callers pop it when the turn ends. Raises on any failure — callers
        deny with :meth:`deny_explicit_turn` and never stringify the exception.
        """
        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.auth import aauthorize_event, fresh_socket_request
        from .auth.core import enforce_object_permission, has_async_check_permissions

        if not has_async_check_permissions(view):
            return await sync_to_async(self.authorize_explicit_turn_sync)(view)
        binding = self._explicit_mount_binding
        if view is None or view is not self.view_instance or binding is None:
            raise ExposureError("Explicit turn has no mounted owner")
        # ``async def check_permissions``: awaited on the loop, not the sync thread.
        request = await aauthorize_event(
            view, await sync_to_async(fresh_socket_request)(view), binding
        )
        await sync_to_async(enforce_object_permission)(view, request)
        # Authorization hooks are application code; their success does not
        # prove the owner was left in place.
        if view is not self.view_instance:
            raise ExposureError("Explicit turn owner replaced during authorization")
        view._djust_event_request = request
        return request

    def authorize_explicit_turn_sync(self, view: Any) -> Any:
        """The synchronous body of :meth:`authorize_explicit_turn`.

        For a view whose ``check_permissions`` is not ``async def``: the whole
        check (owner, fresh session and Django auth, object permission, owner
        again, stash) in one call on a Django thread. The worker-pool push turn
        (#4152) runs it inside the same hop as the push hooks, before them.
        Raises on any failure, like the async form.
        """
        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.auth import authorize_event, fresh_socket_request
        from .auth.core import enforce_object_permission

        binding = self._explicit_mount_binding
        if view is None or view is not self.view_instance or binding is None:
            raise ExposureError("Explicit turn has no mounted owner")
        request = authorize_event(view, fresh_socket_request(view), binding)
        enforce_object_permission(view, request)
        # Authorization hooks are application code; their success does not
        # prove the owner was left in place.
        if view is not self.view_instance:
            raise ExposureError("Explicit turn owner replaced during authorization")
        view._djust_event_request = request
        return request

    async def deny_explicit_turn(self) -> None:
        """The foreground event denial, for a turn whose authority was revoked.

        The view is torn down with the shared teardown once the socket is
        closed (#3250 review L1): nulling it alone left its background work,
        waiters and live handles to a disconnect that no longer saw it.
        """
        from djust._internal.transport.child_lifecycle import (
            arelease_root_view,
            fire_view_disconnected,
        )

        view = self.view_instance
        self.view_instance = None
        await self.transport.send_error(
            "Event authorization failed. Please reload the page.",
            code="permission_denied",
        )
        await self.transport.close(code=4403)
        if view is not None:
            try:
                await fire_view_disconnected(view)
            finally:
                await arelease_root_view(view, navigation=False, reason="view_disconnect")

    def _save_explicit_root(self, view: Any, request: Any) -> None:
        """Sync body of the root save: the binding check, projection and write.

        One Django-thread hop (see :func:`_run_explicit_save`). A binding that
        no longer matches the mount is a refusal, raised before any write.
        """
        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.sessions import request_binding, save_server_state

        if request_binding(request) != self._explicit_mount_binding:
            raise ExposureError("Explicit persistence requires current authorization")
        save_server_state(view, request)
        # Set only after the check passed and the save returned (#3997).
        self._explicit_binding_verified = request

    def _save_explicit_children(self, view: Any, request: Any) -> None:
        """Sync body of the child-tree save; same shape as the root's."""
        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.child_persistence import save_child_states
        from djust._internal.exposure.sessions import request_binding

        if request_binding(request) != self._explicit_mount_binding:
            raise ExposureError("Child persistence requires current authorization")
        save_child_states(view, request)

    async def commit_explicit_turn(
        self,
        view: Any,
        *,
        source: str,
        children: bool = True,
        async_batch: Optional[str] = None,
        async_result: bool = False,
        released: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Persist an authorized explicit turn before any success frame.

        Saves the root's declared server fields (and, unless the caller saves
        them itself, the child tree) under the turn's authorized request. A
        failed or timed-out save withholds the success frame: the client gets a
        static ``state_error`` and the next update is full HTML, the child
        path's contract (ADR-038 E3, "failed storage without stale delivery").
        Legacy views return True untouched; their saves stay best-effort.

        What withholding guarantees: the browser never shows, and never holds a
        signed snapshot token for, a state that storage does not have. So a
        reconnect (another process, a restart) can only restore what the user
        last saw or something newer, never something older.

        The turn waits for its save while holding the runtime's event lock,
        so the page's next event starts only once this one is stored (#4098):
        a burst of events is applied, saved and acknowledged one by one, in
        order. The wait is ``DJUST_EXPLICIT_STATE_SAVE_TIMEOUT`` (2 s by
        default).

        A save that outruns that deadline (#3200) keeps the guarantee but is
        not a failure: the values stay on the view, the error is ``transient`` and
        does not tell the user to reload, and one catch-up turn
        (:meth:`_schedule_explicit_catch_up`) later commits them and sends
        full HTML. Storage that keeps missing the deadline, or a catch-up that
        cannot finish, ends in the terminal reload error. A refused save
        (identity changed) or a storage exception is terminal too.

        ``released`` (background results, #4211): True once the work no longer
        belongs to the live view. Checked as the first step of each save's own
        thread step (and of the deferred path's check), so a teardown that
        lands while the save waits for its thread stores nothing; the turn
        then returns False without a frame or an error.
        """
        from djust._internal.exposure.core import ExposureError, SessionRevoked
        from djust._internal.exposure.sessions import StateLimitExceeded
        from .state_store import StateStoreError

        from djust._internal.state.save_policy import DEFERRED, deferrable, save_mode
        from .state_store import StateSuperseded

        # The one place a socket turn's save is decided (``_save_policy``):
        # immediate (below) unless the project set an interval and nothing
        # about this turn needs it in storage before its frame.
        mode = save_mode(view, self.transport, source=source, async_result=async_result)
        self._explicit_binding_verified = None
        extra = self._explicit_error_fields(view, source=source, async_batch=async_batch)
        if mode == DEFERRED:
            return await self._defer_explicit_turn(
                view, extra, children=children, async_batch=async_batch, released=released
            )
        if self._state_dirty_view is view:
            # Earlier turns' changes are in memory only: this turn's "nothing
            # changed" hint does not cover them, so the save compares the
            # whole view with what is stored.
            view.__dict__["_djust_auto_changed"] = None
        try:
            request = getattr(view, "_djust_event_request", None)
            if request is None:
                raise ExposureError("Explicit persistence requires current authorization")
            await _run_explicit_save(
                self,
                _unless_released(lambda: self._save_explicit_root(view, request), released),
                deadline=self._explicit_save_deadline(),
            )
        except _WorkReleased:
            return False
        except ExplicitSaveDeferred as deferred:
            # The turn's values are on the view; the store has them only once
            # this save lands (#4095 reads it).
            self._explicit_unlanded = (
                deferred.work if deferred.work is not None else _SAVE_NEVER_STARTED
            )
            await self._explicit_save_deferred(view, extra, child=False, waited=deferred.waited)
            return False
        except SessionRevoked:
            # The session this socket reused within its recheck window (#4399)
            # was logged out, flushed or expired elsewhere: refused as the
            # next event's fresh read would have refused it. Nothing was saved.
            await self.deny_explicit_turn()
            return False
        except LateSaveDropped:
            # Another request logged the session out while this save ran: the
            # save was dropped before writing (#3247). The page's session is
            # gone, so this is the reload error, without a failure traceback.
            view._force_full_html = True
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        except StateLimitExceeded as refused:
            if deferrable(view):
                # Option A (design: save frequency): with saves deferred the
                # page may already show changes the store does not have, so
                # going back to the store would undo them; the turn is served
                # and the last state that fit stays stored. This turn asked for
                # its save (save=True, save_state(), a session write, a URL
                # change), so the page is told every time it cannot be made,
                # and what the handler wrote to the session is still stored.
                await self._note_over_limit(view, refused, interactive=True, every_time=True)
                if not await self._save_session_writes_in_order(view, extra, released):
                    return False
                self._mark_state_dirty(view)
                if children:
                    return await self._persist_explicit_children_after_event(
                        view, async_batch=async_batch, released=released
                    )
                return True
            return await self._refuse_over_limit_turn(view, refused, extra)
        except StateStoreError as refused_by_store:
            if isinstance(refused_by_store, StateSuperseded):
                # The holder fence: another connection or request restored
                # this tab since; nothing it saved may be replaced from here.
                self._forget_state_flush()
            # ``DJUST_STATE_STORE_STRICT`` (#4132): the state store could not
            # take this turn's state and the project asked for the event to be
            # refused. Nothing was written; the store's failure was logged
            # where it happened, once, so nothing is logged again here.
            view._force_full_html = True
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        except Exception as exc:  # noqa: BLE001 — storage errors can carry server-only values
            from djust._internal.exposure.diagnostics import log_failure_for

            view._force_full_html = True
            log_failure_for(
                logger,
                (view,),
                exc,
                "Explicit state save failed; success frame withheld: %s",
                exc,
                level="warning",
                traceback=True,
            )
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        self._explicit_save_succeeded()
        self._state_saved(view)
        if children:
            return await self._persist_explicit_children_after_event(
                view, async_batch=async_batch, released=released
            )
        return True

    # ------------------------------------------------------------------ #
    # Deferred saves (``_save_policy``, design: save frequency)
    # ------------------------------------------------------------------ #

    async def _defer_explicit_turn(
        self,
        view: Any,
        extra: Dict[str, Any],
        *,
        children: bool,
        async_batch: Optional[str],
        released: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """A turn whose save is left to the flush: it writes nothing and
        holds no storage wait before its frame.

        What stays on every turn: the refusal of a turn whose identity no
        longer matches the mount (the check the save made, one thread hop),
        and the child tree's own save, which is declared state. The view is
        marked changed when the turn changed it (or cannot tell), and the
        first such turn arms the one-shot timer.

        ``released`` (see :meth:`commit_explicit_turn`): checked in the check's
        thread step and again on the loop before the change is marked owed, so
        work torn down meanwhile leaves nothing for a flush to store (#4211).
        """
        from djust._internal.state.automatic_state import turn_changed_state
        from djust._internal.exposure.core import ExposureError
        from djust._internal.exposure.sessions import request_binding

        if view.__dict__.get("_djust_auto_superseded"):
            # Another connection or request holds this tab now: nothing this
            # view shows can be saved (design: save frequency).
            await self._send_superseded(view, extra)
            return False
        request = getattr(view, "_djust_event_request", None)

        def check() -> None:
            if released is not None and released():
                raise _WorkReleased
            if request is None or request_binding(request) != self._explicit_mount_binding:
                raise ExposureError("Explicit persistence requires current authorization")

        try:
            await sync_to_async(check)()
            if released is not None and released():
                raise _WorkReleased
        except _WorkReleased:
            return False
        except Exception:  # noqa: BLE001 — identity errors may carry values; never logged
            view._force_full_html = True
            logger.warning(
                "Explicit turn refused: its identity no longer matches the mount; nothing saved"
            )
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        self._explicit_binding_verified = request
        if turn_changed_state(view):
            self._mark_state_dirty(view)
        if children:
            return await self._persist_explicit_children_after_event(
                view, async_batch=async_batch, released=released
            )
        return True

    def _mark_state_dirty(self, view: Any) -> None:
        """``view`` holds a change no save has written: arm the timer once.

        The state the page is shown is then one turn serial past the store's
        (#4164 item 1), and the connection joins its tab's flush group, so a
        reconnect elsewhere can ask it to save (:mod:`djust._internal.state.state_flush_request`).
        """
        from djust._internal.state.automatic_state import note_unsaved_change

        note_unsaved_change(view)
        if self._state_dirty_view is not view:
            self._state_dirty_view = view
            self._state_flush_failures = 0
        _UNSAVED_RUNTIMES.add(self)
        if self._state_timer is None:
            self._arm_state_timer(view)
        if not view.__dict__.get("_djust_flush_group_joined"):
            join = getattr(self.transport, "join_state_flush_group", None)
            if callable(join):
                view.__dict__["_djust_flush_group_joined"] = True  # once per view
                task = asyncio.ensure_future(self._join_flush_group(view, join))
                self._flush_group_task = task

    async def _join_flush_group(self, view: Any, join: Callable[[str], Any]) -> None:
        from djust._internal.state.state_flush_request import flush_group

        try:
            # Named at the mount, in its own hop (``_load_and_name_flush_group``);
            # a view mounted another way is named here, in one hop.
            group = view.__dict__.get("_djust_flush_group")
            if group is None:
                request = view.__dict__.get("_djust_event_request") or getattr(
                    view, "request", None
                )
                group = await sync_to_async(flush_group)(view, request)
                view.__dict__["_djust_flush_group"] = group or ""
            if group:
                await join(group)
        except Exception:  # noqa: BLE001 — the interval and the close still save
            logger.warning("djust: could not join the tab's state flush group")

    async def answer_flush_request(self) -> None:
        """Another connection of this tab is mounting and the store is behind
        what this page showed: save now (#4164 item 1). As the interval's
        flush: a busy connection or a failure is retried, one refusal does not
        drop the change; the locks are waited for at most
        :data:`_FLUSH_REQUEST_LOCK_WAIT_S`."""
        view = self._state_dirty_view
        if not self.state_unsaved:
            return
        if not await self.flush_state(reason="flush_request") and self.state_unsaved:
            if self._state_timer is None:
                self._arm_state_timer(view)  # the interval keeps trying

    def _arm_state_timer(self, view: Any, delay: Optional[float] = None) -> None:
        """One ``call_later`` per connection, armed by the first unsaved change
        and never pushed back by later ones, so the state is saved no later
        than the interval after it. The jitter only shortens the delay."""
        from djust._internal.state.save_policy import interval_for

        if self._state_timer is not None:
            self._state_timer.cancel()
        if delay is None:
            delay = interval_for(view) * _state_jitter()
        loop = asyncio.get_running_loop()
        self._state_timer_delay = delay  # what it was armed with (introspection, tests)
        self._state_timer = loop.call_later(delay, self._state_timer_fired)

    def _state_timer_fired(self) -> None:
        """The timer's callback: it only schedules the flush, never locks."""
        self._state_timer = None
        self._state_flush_task = asyncio.ensure_future(self._timed_flush())

    async def _timed_flush(self) -> None:
        # The turn that armed the timer may have been an SSE POST's: its
        # request's executors are gone by now (#3200).
        _detach_from_finished_request()
        await self.flush_state(reason="interval")

    def _cancel_state_timer(self) -> None:
        if self._state_timer is not None:
            self._state_timer.cancel()
            self._state_timer = None

    def _state_saved(self, view: Any) -> None:
        """A save wrote ``view``'s whole current state: nothing is owed."""
        self._state_too_large_noticed = None
        self._state_flush_refusals = 0
        if self._state_dirty_view is view:
            self._state_dirty_view = None
            self._state_flush_failures = 0
            self._cancel_state_timer()
            _UNSAVED_RUNTIMES.discard(self)

    def _forget_state_flush(self) -> None:
        """Nothing is to be flushed any more (the view went, or another
        holder owns its state)."""
        self._state_dirty_view = None
        self._state_flush_failures = 0
        self._state_flush_refusals = 0
        self._cancel_state_timer()
        _UNSAVED_RUNTIMES.discard(self)

    @property
    def state_unsaved(self) -> bool:
        """Whether this connection's view holds a change storage does not have."""
        return self._state_dirty_view is not None and self._state_dirty_view is self.view_instance

    @contextlib.asynccontextmanager
    async def _flush_locks(self, wait: float) -> AsyncIterator[None]:
        """The locks every turn holds (the explicit turn lock, then the
        transport's render lock), each waited for at most ``wait`` seconds;
        :class:`_TurnLockBusy` when one is still held then."""
        from .websocket import _acquire_render_lock

        explicit = self._explicit_event_lock
        try:
            await _acquire_render_lock(explicit, wait)
        except asyncio.TimeoutError:
            raise _TurnLockBusy() from None
        try:
            lock_of = getattr(self.transport, "turn_lock", None)
            render = lock_of() if callable(lock_of) else None
            if render is not None:
                try:
                    await _acquire_render_lock(render, wait)
                except asyncio.TimeoutError:
                    raise _TurnLockBusy() from None
            try:
                yield
            finally:
                if render is not None:
                    render.release()
        finally:
            explicit.release()

    async def flush_state(self, *, reason: str = "interval") -> bool:
        """Write the view's current state if a deferred turn left it unsaved.

        A save-only server turn, modelled on the catch-up turn: under the turn
        locks, with fresh authorization (a session logged out meanwhile is not
        written), through :func:`_run_explicit_save` (ordered with every other
        save of this runtime). ``reason``: ``"interval"`` (the timer; a busy
        connection is retried shortly, a failure with backoff),
        ``"disconnect"`` / ``"navigation"`` / ``"shutdown"`` (nobody waits on
        them interactively: the 10 s cap for the locks and the save, no
        retry). Never raises; True when nothing is owed afterwards.
        """
        from djust._internal.exposure.sessions import MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S

        view = self._state_dirty_view
        if view is None:
            self._cancel_state_timer()
            return True
        if view is not self.view_instance:
            self._forget_state_flush()  # the view it was owed for is gone
            return True
        interactive = reason in _LIVE_FLUSHES
        if reason == "flush_request":
            wait = _FLUSH_REQUEST_LOCK_WAIT_S
        elif interactive:
            wait = _STATE_FLUSH_LOCK_WAIT_S
        else:
            wait = MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S
        try:
            async with self._flush_locks(wait):
                if self._state_dirty_view is not view or self.view_instance is not view:
                    return True
                return await self._flush_locked(
                    view,
                    reason,
                    deadline=None if interactive else MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S,
                )
        except _TurnLockBusy:
            if interactive:
                self._arm_state_timer(view, delay=_STATE_FLUSH_RETRY_S)
            else:
                logger.warning(
                    "djust: view state not saved at %s: the connection stayed busy", reason
                )
            return False
        except Exception as exc:  # noqa: BLE001 — never raises; values stay out of the log
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(logger, (view,), exc, "View state flush failed: %s", exc)
            self._state_flush_failed(view, interactive)
            return False

    async def _flush_locked(self, view: Any, reason: str, *, deadline: Optional[float]) -> bool:
        from djust._internal.exposure.sessions import StateLimitExceeded
        from .state_store import StateSuperseded

        self._cancel_state_timer()
        interactive = reason in _LIVE_FLUSHES
        try:
            await self.authorize_explicit_turn(view)
        except Exception as exc:  # noqa: BLE001 — no auth provider values on the wire/log
            if _is_refusal(exc):
                # Logged out, or no longer permitted: nothing is written into
                # a session that is no longer this user's. Not at once,
                # though, while the connection is up: the ``cache`` session
                # engine reads a cache error as an empty session, which looks
                # exactly like a logout, so a refusal is final only when it
                # repeats (or at a close, which cannot try again).
                self._state_flush_refusals += 1
                if not interactive or self._state_flush_refusals >= _REFUSALS_BEFORE_FORGET:
                    logger.info(
                        "djust: view state not saved at %s: the turn is not authorized", reason
                    )
                    self._forget_state_flush()
                    return False
                self._state_flush_failed(view, interactive, counted=False)
                return False
            # Anything else (the session store or database failing to answer)
            # is not a refusal: the change stays owed and is tried again, and
            # the close's flush still writes it once storage is back.
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                exc,
                "View state flush could not authorize (storage?): %s",
                exc,
                level="warning",
            )
            self._state_flush_failed(view, interactive)
            return False
        request = view.__dict__.get("_djust_event_request")
        try:
            # The flush compares the whole view with what is stored.
            view.__dict__["_djust_auto_changed"] = None
            await _run_explicit_save(
                self, lambda: self._save_explicit_root(view, request), deadline=deadline
            )
        except StateSuperseded:
            self._forget_state_flush()
            if interactive:
                # The connection is still up: the page is told at once, not at
                # its next immediate turn (its deferred turns would otherwise
                # go on answering with changes nothing will save).
                extra = self._explicit_error_fields(view, source="async")
                await self._send_superseded(view, extra)
            return False
        except LateSaveDropped:
            self._forget_state_flush()  # the session was logged out meanwhile
            return False
        except StateLimitExceeded as refused:
            # Option A of the design: the store keeps the last state that fit,
            # the view keeps its values (the page already shows them), and the
            # page is told once per field and limit until a save succeeds.
            # Later flushes try again, so a state that shrinks is saved.
            await self._note_over_limit(view, refused, interactive=interactive)
            self._state_flush_failed(view, interactive, counted=False)
            return False
        except ExplicitSaveDeferred:
            # Still running: it lands in order; the next flush writes after it.
            self._state_flush_failed(view, interactive)
            return False
        except Exception as exc:  # noqa: BLE001 — storage errors can carry values
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger, (view,), exc, "View state flush failed: %s", exc, level="warning"
            )
            self._state_flush_failed(view, interactive)
            return False
        finally:
            view.__dict__.pop("_djust_event_request", None)
        self._explicit_save_succeeded()
        self._state_saved(view)
        return True

    async def _save_session_writes_in_order(
        self, view: Any, extra: Dict[str, Any], released: Optional[Callable[[], bool]]
    ) -> bool:
        """Store an over-limit turn's ``request.session`` writes (#4164 item 3).

        Through :func:`_run_explicit_save`, like every other save of this
        runtime: it waits for a save still running, so an older write cannot
        land after it, and it is bounded by the turn's save deadline. Past the
        deadline the write keeps running in order and the turn is served (its
        state is the view's, as with any over-limit turn). False when the
        session could not be written (the page gets the reload error) or the
        work was released (#4211)."""
        try:
            await _run_explicit_save(
                self,
                _unless_released(lambda: _save_session_writes(view), released),
                deadline=self._explicit_save_deadline(),
            )
        except _WorkReleased:
            return False
        except ExplicitSaveDeferred:
            logger.warning(
                "djust: the session writes of an over-limit turn outran the save deadline; "
                "they are stored when the save lands"
            )
        except LateSaveDropped:
            view._force_full_html = True
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        except Exception as exc:  # noqa: BLE001 — storage errors can carry values
            from djust._internal.exposure.diagnostics import log_failure_for

            view._force_full_html = True
            log_failure_for(
                logger,
                (view,),
                exc,
                "Session writes of an over-limit turn not stored: %s",
                exc,
                level="warning",
            )
            self._mark_state_dirty(view)  # the view keeps its values, as served or not
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        return True

    async def _note_over_limit(
        self, view: Any, refused: Any, *, interactive: bool, every_time: bool = False
    ) -> None:
        """Option A: one WARNING and one non-terminal ``state_too_large`` frame
        per field and limit, until a save lands (``every_time``: a save the
        turn asked for, told each time). ``interactive``: the frame goes to a
        page that is still connected (not at a close)."""
        notice = (refused.field, refused.limit)
        if notice == self._state_too_large_noticed and not every_time:
            return
        self._state_too_large_noticed = notice
        logger.warning(
            "djust: view state not saved: field %s over its %s limit; the last "
            "state that fit stays stored and the view keeps its values",
            sanitize_for_log(refused.field),
            refused.limit,
        )
        if interactive:
            await self.transport.send_error(
                refused.user_message, code="state_too_large", source="async"
            )

    async def _send_superseded(self, view: Any, extra: Dict[str, Any]) -> None:
        """The reload error of a view whose tab another holder took."""
        view._force_full_html = True
        await self.transport.send_error(
            "State unavailable. Please reload the page.", code="state_error", **extra
        )

    def _state_flush_failed(self, view: Any, interactive: bool, *, counted: bool = True) -> None:
        """Keep the change owed; retry with backoff while the connection is up.
        ``counted``: a storage failure (a refusal over the size limit is not)."""
        from djust._internal.state.save_policy import MAX_INTERVAL_S, interval_for

        if not counted:
            if interactive and self._state_dirty_view is view:
                self._arm_state_timer(view)
            return
        self._state_flush_failures += 1
        count = self._state_flush_failures
        if count == 3 or (count > 3 and count & (count - 1) == 0):
            logger.warning(
                "djust: view state could not be saved %d times in a row; the view keeps "
                "working and its changes stay unsaved until a save succeeds",
                count,
            )
        if count == 3 and interactive and self.view_instance is view:
            # #4164 item 1: the page is told once that what it shows is not
            # saved yet (a reconnect now would restore an older state). The
            # notice is transient: the page's next update clears it.
            extra = self._explicit_error_fields(view, source="async")
            extra.pop("state_snapshot_signed", None)
            self._unsaved_notice = asyncio.ensure_future(
                self.transport.send_error(
                    _UNSAVED_NOTICE_MESSAGE, code="state_error", transient=True, **extra
                )
            )
        if interactive and self._state_dirty_view is view:
            self._arm_state_timer(view, delay=min(interval_for(view) * count, MAX_INTERVAL_S))

    async def _refuse_over_limit_turn(self, view: Any, refused: Any, extra: Dict[str, Any]) -> bool:
        """A turn whose declared server state is over its limits (#4095).

        Nothing was written: the store still holds the last state that fit.
        The view goes back to that stored state (:func:`apply_restored_state`,
        which also runs ``handle_restore``), so the view, the store and the
        page (whose success frame is withheld) agree, and the next event starts
        from what is saved. Keeping the oversized value in memory only would
        fail every later save and show the user a value a reconnect silently
        loses. What the refused handler queued for after its turn (background
        work, push events, flash, page metadata, a layout swap, deferred
        callbacks, navigation) is discarded with its state: its effects were
        refused. The user gets an error naming the field and the limit; the
        next update is full HTML. Values the handler set on fields that are
        not persisted stay, as after any turn.

        The reload error instead, when going back to the store would lose
        something: when an earlier turn's save was deferred and has not landed
        (:meth:`_explicit_store_behind`), the store is behind the view and the
        user was told that turn's change would appear; rolling back to the
        store would drop it silently. The refused turn's change cannot be told
        apart from it in memory, so the page is asked to reload, which says so,
        and the pending catch-up, which would only try to save the oversized
        value, is withdrawn. Also when there is no stored state to go back to,
        or reading or restoring it fails.
        """
        from djust._internal.exposure.sessions import load_server_state

        view._force_full_html = True
        request = getattr(view, "_djust_event_request", None)
        restored = None
        if self._explicit_store_behind():
            logger.warning(
                "Explicit state over its limits while an earlier save has not landed; "
                "asking for a reload"
            )
            self._withdraw_explicit_catch_up()
        else:
            try:
                restored = await sync_to_async(load_server_state)(view, request)
                if restored is not None:
                    _discard_turn_effects(view)
                    await apply_restored_state(view, restored, request)
            except Exception as exc:  # noqa: BLE001 — storage/hook errors can carry values
                from djust._internal.exposure.diagnostics import log_failure_for

                log_failure_for(logger, (view,), exc, "Restoring saved state failed: %s", exc)
                restored = None
            if restored is None:
                logger.warning("Explicit state over its limits and no saved state to go back to")
        if restored is None:
            await self.transport.send_error(
                "State unavailable. Please reload the page.", code="state_error", **extra
            )
            return False
        logger.warning(
            "Explicit state save refused: field %s over its %s limit; the saved state was kept",
            sanitize_for_log(refused.field),
            refused.limit,
        )
        await self.transport.send_error(refused.user_message, code="state_too_large", **extra)
        # Work ``handle_restore`` queued belongs to the restored state.
        from .mixins.async_work import has_pending_async_work

        if has_pending_async_work(view):
            self._dispatch_async_work(None)
        return False

    def _withdraw_explicit_catch_up(self) -> None:
        """Cancel a scheduled catch-up turn that has not started its own turn."""
        catch_up = self._explicit_catch_up
        if (
            catch_up is not None
            and not catch_up.done()
            and not self._in_explicit_catch_up
            and catch_up is not asyncio.current_task()
        ):
            catch_up.cancel()

    @staticmethod
    def _explicit_error_fields(
        view: Any, *, source: Optional[str], async_batch: Optional[str] = None
    ) -> Dict[str, Any]:
        """The static fields of an explicit root's ``state_error`` frame."""
        extra: Dict[str, Any] = {"source": source} if source else {}
        if async_batch:
            extra["async_batch"] = async_batch
        view_path = getattr(view, "_djust_mount_view_path", None)
        if (
            isinstance(view_path, str)
            and view_path
            and not getattr(view, "_djust_slot_target", None)
        ):
            # The withheld success frame would have refreshed or revoked the
            # client's signed snapshot; the error revokes it instead, so a
            # token captured before this turn cannot outlive the failed save.
            extra["view"] = view_path
            extra["state_snapshot_signed"] = None
        return extra

    def _explicit_save_deadline(self) -> Optional[float]:
        """The catch-up's save is not interactive: it gets the 10 s cap."""
        from djust._internal.exposure.sessions import MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S

        return MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S if self._in_explicit_catch_up else None

    def _explicit_save_succeeded(self) -> None:
        self._explicit_commits += 1
        self._explicit_deferrals = 0
        self._explicit_unlanded = None

    def _explicit_store_behind(self) -> bool:
        """Whether the store may lack values the view holds (#4095).

        True when the last deferred root save never started or did not land
        (failed, cancelled or still running) and no save has succeeded since:
        those values are in memory only, and the catch-up turn would save
        them. A deferred save that landed carried every value up to it.
        """
        if self.state_unsaved:
            return True  # a deferred turn's change is in memory only
        unlanded = self._explicit_unlanded
        if unlanded is None:
            return False
        if unlanded is _SAVE_NEVER_STARTED or not unlanded.done() or unlanded.cancelled():
            return True
        return unlanded.exception() is not None

    async def _explicit_save_deferred(
        self, view: Any, extra: Dict[str, Any], *, child: bool, waited: Optional[float] = None
    ) -> None:
        """Answer a turn whose save missed its deadline (#3200).

        Normally a transient error plus one catch-up turn. It escalates to the
        terminal reload error when the save is the catch-up's own, after
        ``_EXPLICIT_MAX_DEFERRALS`` consecutive deferrals, when the pending
        save has been running for the 10 s cap, or when the turn itself
        ``waited`` that cap for storage (a deadline set to 10 s, #4098): storage is not
        recovering, and promising an update that will not come is worse than
        asking for a reload (review I-a).
        """
        from djust._internal.exposure.sessions import MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S

        view._force_full_html = True
        self._explicit_deferrals += 1
        pending = self._explicit_save_pending
        # Stuck counts from when the save started RUNNING: one that is only
        # queued for a thread has not used any storage time (#3229 R1).
        stuck = _save_running_for(pending) >= MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S or (
            waited is not None and waited >= MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S
        )
        if (
            self._in_explicit_catch_up
            or self._explicit_deferrals >= _EXPLICIT_MAX_DEFERRALS
            or stuck
        ):
            logger.warning("Explicit state save keeps missing its deadline; asking for a reload")
            await self.transport.send_error(
                "Child state unavailable. Please reload the page."
                if child
                else "State unavailable. Please reload the page.",
                code="state_error",
                **extra,
            )
            return
        logger.warning(
            "Explicit state save exceeded its storage deadline; success frame "
            "withheld, a catch-up turn saves again"
        )
        await self.transport.send_error(
            _EXPLICIT_SAVE_DEFERRED_MESSAGE, code="state_error", transient=True, **extra
        )
        self._schedule_explicit_catch_up(view)

    def _schedule_explicit_catch_up(self, view: Any) -> None:
        """Bring the browser up to date after a deferred explicit save (#3200).

        The deferred turn's values are on the view but the browser shows the
        previous state, and its next event would be built from that stale DOM.
        Once the pending save settles (waited for up to the 10 s cap), and
        unless a later turn has committed in the meantime, this runs ONE
        server-originated turn under the same lock and fresh authorization as a
        background result: it commits the current values with the 10 s cap as
        its deadline (the ordering makes that the newest write) and sends full
        HTML with ``source="async"``.

        It never schedules another catch-up. If storage still has not
        answered, if authorization is refused, or if its own save or render
        fails, it sends the terminal reload error instead, so the transient
        message's promise is always either kept or withdrawn.

        The deferred turn returned before dispatching any ``start_async`` work
        its handler queued; the catch-up dispatches it once it has sent its
        frame (#3945). A later turn that commits first dispatches it instead,
        since it drains the same queue.
        """
        if self._explicit_catch_up is not None and not self._explicit_catch_up.done():
            return
        commits = self._explicit_commits
        pending = self._explicit_save_pending

        async def catch_up() -> None:
            from djust._internal.exposure.sessions import MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S

            _detach_from_finished_request()
            if pending is not None and not pending.done():
                # Waits without raising: a still-running save is handled under
                # the lock below, and a failed one is logged by its callback.
                await asyncio.wait({pending}, timeout=MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S)
            if self.view_instance is not view or self._explicit_commits != commits:
                return
            async with self._explicit_event_lock, self.transport.event_context(view):

                async def complete() -> None:
                    if self.view_instance is not view or self._explicit_commits != commits:
                        return
                    self._in_explicit_catch_up = True
                    try:
                        if pending is not None and not pending.done():
                            await self._explicit_catch_up_failed(view, "storage is not answering")
                            return
                        try:
                            await self.authorize_explicit_turn(view)
                        except Exception:  # noqa: BLE001 — no auth provider values on the wire/log
                            await self._explicit_catch_up_failed(view, "not authorized")
                            return
                        if not await self.commit_explicit_turn(view, source="async"):
                            return  # it sent the terminal error (a catch-up never defers twice)
                        snapshot_fields = await self._explicit_event_snapshot(view)
                        # Background work the deferred turn queued with
                        # start_async() (#3945). That turn returned before its
                        # acknowledgement, and so before dispatching it; the
                        # work waited on the view, and the page waited for its
                        # result forever. The catch-up frame announces it
                        # (async_pending + async_batch) and it starts after the
                        # frame, as it would have after the turn's own.
                        from djust._internal.transport.async_batch import AsyncBatch

                        batch = AsyncBatch(view)
                        await self._render_async_result(
                            None,
                            snapshot_fields={**snapshot_fields, **batch.fields()},
                            force_html=True,
                        )
                        self._dispatch_async_work(None, batch)
                    except Exception:  # noqa: BLE001 — render/provider errors may carry values
                        await self._explicit_catch_up_failed(view, "render failed")
                    finally:
                        self._in_explicit_catch_up = False
                        view.__dict__.pop("_djust_event_request", None)

                await self._run_async_result_turn(view, None, complete, source="catch_up")

        self._explicit_catch_up = asyncio.ensure_future(catch_up())

    async def _explicit_catch_up_failed(self, view: Any, reason: str) -> None:
        """Withdraw the transient promise: the catch-up could not deliver."""
        logger.warning("Explicit catch-up turn could not finish (%s); asking for a reload", reason)
        try:
            await self.transport.send_error(
                "State unavailable. Please reload the page.",
                code="state_error",
                **self._explicit_error_fields(view, source="async"),
            )
        except Exception:  # noqa: BLE001 — a closed transport has nobody to tell
            logger.debug("Explicit catch-up failure could not be delivered")

    async def _persist_explicit_children_after_event(
        self,
        view: Any,
        *,
        request: Any = None,
        async_batch: Optional[str] = None,
        mounted: bool = True,
        released: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Save the authorized child tree before acknowledging a parent event.

        ``mounted=False`` is the mount path: the browser has no page yet, so a
        deferred save there cannot be caught up and stays the terminal
        reload error it was before #3200.

        ``released``: as for :meth:`commit_explicit_turn` (#4211).
        """
        from djust._internal.exposure.core import ExposureError

        if (
            request is None
            and not getattr(view, "_child_views", None)
            and not getattr(view, "_explicit_child_state_tracked", False)
        ):
            # Mount scans for an existing index under fresh authorization.
            # A view with no children/index has no child persistence work;
            # retain the independent snapshot-invalidation acknowledgement.
            return True
        child_extra: Dict[str, Any] = (
            {"source": "async", "async_batch": async_batch} if async_batch else {}
        )
        try:
            if request is None:
                request = getattr(view, "_djust_event_request", None)
            if request is None:
                raise ExposureError("Child persistence requires current authorization")
            await _run_explicit_save(
                self,
                _unless_released(lambda: self._save_explicit_children(view, request), released),
                deadline=self._explicit_save_deadline(),
            )
        except _WorkReleased:
            return False
        except ExplicitSaveDeferred as deferred:
            if not mounted:
                # No mount frame will be sent, so there is nothing to catch up.
                logger.warning("Explicit child state save at mount exceeded its storage deadline")
                await self.transport.send_error(
                    "Child state unavailable. Please reload the page.", code="state_error"
                )
                return False
            # Same contract as the root (#3200): withheld, not failed.
            await self._explicit_save_deferred(
                view, child_extra, child=True, waited=deferred.waited
            )
            return False
        except Exception:  # noqa: BLE001 — no provider values or success frame on failure
            # Rendering may already have advanced the server VDOM. The browser
            # received no matching update, so the next success must send HTML.
            view._force_full_html = True
            await self.transport.send_error(
                "Child state unavailable. Please reload the page.",
                code="state_error",
                **child_extra,
            )
            return False
        self._explicit_save_succeeded()
        return True

    @_runtime_diagnostic_scope
    async def _render_and_send(
        self,
        *,
        event_name: str,
        cache_request_id: Optional[str] = None,
        has_async: bool = False,
        force_html: Union[bool, str] = False,
        event_ref: Optional[int] = None,
        scoped_component: Optional[Any] = None,
        snapshot_fields: Optional[Dict[str, Any]] = None,
        async_batch: Optional["AsyncBatch"] = None,
    ) -> None:
        """Re-render after an event handler and emit the appropriate frame.

        ``scoped_component`` (ADR-032 D5): the bound component the event
        resolved to — the ONE assign that changed, per
        :func:`_scoped_component_for`. When the remaining gates hold
        (:meth:`_render_scoped_component`) only its subtree is diffed and the
        same ``patch`` frame goes out with ``timing.scope == "component"``;
        otherwise this is today's page render, unchanged.

        Decides between ``patch`` (VDOM diff available) and ``html_update``
        (no diff or compression fallback). Mirrors the legacy
        ``_sse_handle_event`` render branch.

        ``force_html`` (the view's raw ``_force_full_html`` flag, read by the
        caller): when ``True``, discard the VDOM patches and send a full
        ``html_update`` instead — mirrors WS handle_event
        (websocket.py:4039-4040). ``set_changed_keys()``'s
        ``RENDER_REQUESTED`` (#4286) is truthy, so it renders the whole page
        (never a scoped component) but keeps the diff. The flag is consumed
        (reset to False) here so a single ``self._force_full_html = True`` in a
        handler forces exactly one full render.

        ``event_ref`` (#560): echoed back on every emitted frame so the client
        can match the response to its pending event request.
        """
        # Bind the mounted view to a non-None local. _render_and_send is only
        # entered after a view-mounted check (and inside event_context, which holds
        # the render lock), so this guard never fires in practice — it narrows
        # Optional[Any] for the type checker and is behavior-equivalent.
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            await self.transport.send_error("View not mounted. Please reload the page.")
            return

        # Consume the explicit full-HTML request (#560/#700 sibling): reset the
        # flag so it forces exactly one render, mirroring WS
        # (websocket.py:4039-4040 / _dispatch_single_event websocket.py:1489).
        if force_html and getattr(view, "_force_full_html", False):
            view._force_full_html = False
        # Measure render duration for the DEBUG-only top-level ``timing`` field the
        # bespoke ``_send_update`` carried (#1908 item 1). Inert in production: the
        # value is stamped onto the frame as ``_timing_render_ms`` and ``on_event_frame``
        # pops it, only re-attaching a top-level ``timing`` when ``_should_expose_timing()``
        # is true. Cheap (one ``perf_counter`` pair) so it stays unconditional.
        _render_start = time.perf_counter()
        scoped: Optional[Tuple[str, str, int]] = None
        if scoped_component is not None and not force_html:
            scoped = await self._render_scoped_component(view, scoped_component)
        html: str
        patches: Optional[str]
        version: int
        if scoped is not None:
            html, patches, version = scoped
        else:
            try:
                from djust._internal.render.child_rendering import render_view_with_diff
                from djust._internal.render.deferred_html import deferring_html

                if getattr(self.transport, "defers_recovery_html", False):
                    # Patches only: the page is serialized if a recovery asks.
                    with deferring_html():
                        html, patches, version = await sync_to_async(render_view_with_diff)(view)
                else:
                    html, patches, version = await sync_to_async(render_view_with_diff)(view)
            except Exception as exc:
                from djust._internal.exposure.diagnostics import restrict_diagnostics

                restrict_diagnostics(view)
                response = handle_exception(
                    exc,
                    error_type="render",
                    view_class=view.__class__.__name__,
                    logger=logger,
                    log_message="Runtime: render error",
                )
                await self.transport.send(response)
                return
            finally:
                _drop_processor_replay(view)
        from djust._internal.exposure.diagnostics import restrict_diagnostics

        restrict_diagnostics(view)
        _render_ms = (time.perf_counter() - _render_start) * 1000

        if not await self._persist_explicit_children_after_event(view):
            return

        def _send_event_frame(
            frame: Dict[str, Any],
            *,
            fallback_reason: Optional[str] = None,
            patch_bytes: Optional[int] = None,
        ) -> Dict[str, Any]:
            """Stamp the render duration + invoke the DEBUG ``on_event_frame`` fold
            (#1908) in-place, then return the frame for ``transport.send``. The
            internal ``_timing_*`` markers are ALWAYS popped before the frame
            leaves this helper, so they can never leak onto the wire."""
            if snapshot_fields is not None:
                frame.update(snapshot_fields)
            if async_batch is not None:
                frame.update(async_batch.fields())
            return self._stamp_event_frame(
                view,
                frame,
                event_name=event_name,
                event_ref=event_ref,
                render_ms=_render_ms,
                scope="component" if scoped is not None else None,
                fallback_reason=fallback_reason,
                patch_bytes=patch_bytes,
            )

        should_reset_form = getattr(view, "_should_reset_form", False)
        if should_reset_form:
            view._should_reset_form = False

        # Honor the explicit full-HTML request: discard the VDOM patches so the
        # render falls into the no-diff ``html_update`` branch below (mirrors WS
        # handle_event websocket.py:4039-4040, which sets ``patches = None`` when
        # ``_force_full_html`` is set). The flag itself was already consumed at
        # the top of this method. Only a real ``True``: set_changed_keys()'s
        # RENDER_REQUESTED forces the render but keeps the diff (#4286).
        if force_html is True:
            patches = None
        if patches is None:
            from djust._internal.render.deferred_html import materialize

            # A frame without patches carries the page: serialize it if the
            # render left it for a recovery (``_deferred_html``).
            html = materialize(view, html, version)

        # Stamp the transport's client-checked wire version (#1858, the #1788
        # parallel-path twin) from the RAW pre-strip render. WS → consumer-owned
        # counter + recovery arming; SSE → Rust ``version`` unchanged. Computed once
        # here so every render branch below (patch / compression-fallback html_update /
        # no-diff html_update) stamps the same wire version. (Reached by SSE today and
        # by any future WS migration of dispatch_event off the bespoke consumer path.)
        wire_version = self.transport.next_client_version(html, version)

        if patches is not None:
            patch_list: Optional[List] = (
                fast_json_loads(patches) if isinstance(patches, str) else patches
            )

            # Patch compression (mirror sse.py legacy). A scoped patch is
            # never compressed: its patches are a component's worth, and the
            # fallback would ship the whole page for a subtree change.
            PATCH_THRESHOLD = 100
            _compressed_patch_count: Optional[int] = None
            if scoped is None and patch_list and len(patch_list) > PATCH_THRESHOLD:
                from djust._internal.render.deferred_html import materialize

                # The size test (and the fallback) need the page itself.
                html = materialize(view, html, version)
                patches_size = len(patches.encode("utf-8")) if isinstance(patches, str) else 0
                html_size = len(html.encode("utf-8")) if html else 0
                if patches_size and html_size < patches_size * 0.7:
                    # The baseline is kept (#4229). ``render_with_diff`` already
                    # stored the tree this HTML was serialized from (its ``dj-id``s
                    # included) and advanced the version, so the client's DOM after
                    # this frame IS the baseline and the next event diffs normally.
                    # (A ``reset()`` here made the next event a full-HTML reply too,
                    # and restarted the Rust version, which SSE stamps on the wire.)
                    _compressed_patch_count = len(patch_list)
                    patch_list = None

            if patch_list is not None:
                msg: Dict[str, Any] = {
                    "patches": patch_list,
                    "version": wire_version,
                    "event_name": event_name,
                    "source": "event",
                }
                if cache_request_id:
                    msg["cache_request_id"] = cache_request_id
                if should_reset_form:
                    msg["reset_form"] = True
                if has_async:
                    msg["async_pending"] = True
                if event_ref is not None:
                    msg["ref"] = event_ref
                _pbytes = (
                    0
                    if not patch_list
                    else (len(patches.encode("utf-8")) if isinstance(patches, str) else None)
                )
                await self._send_render_frame(_send_event_frame(msg, patch_bytes=_pbytes))
            else:
                # Compression fallback — send full HTML.
                html_stripped = view._strip_comments_and_whitespace(html)
                html_content = view._extract_liveview_content(html_stripped)
                # Observability fold (#1907): the WS bespoke path emitted a
                # ``patch_compression`` ``_emit_full_html_update`` signal here
                # (websocket.py:4129). DJE-053 does NOT fire on this branch (it had
                # patches; compression chose HTML), matching the WS bespoke gate.
                # Called defensively (partial test transports are a no-op).
                _on_render = getattr(self.transport, "on_render_emitted", None)
                if _on_render is not None:
                    _on_render(
                        view,
                        reason="patch_compression",
                        version=version,
                        event_name=event_name,
                        html=html,
                        patch_count=_compressed_patch_count,
                    )
                msg = {
                    "html": html_content,
                    "version": wire_version,
                    "event_name": event_name,
                    "source": "event",
                }
                if cache_request_id:
                    msg["cache_request_id"] = cache_request_id
                if should_reset_form:
                    msg["reset_form"] = True
                if has_async:
                    msg["async_pending"] = True
                if event_ref is not None:
                    msg["ref"] = event_ref
                await self._send_render_frame(
                    _send_event_frame(msg, fallback_reason="patch_compression", patch_bytes=0)
                )
        else:
            # No VDOM diff available — send HTML directly.
            if html and hasattr(view, "_strip_comments_and_whitespace"):
                html = view._strip_comments_and_whitespace(html)
            if html and hasattr(view, "_extract_liveview_content"):
                html = view._extract_liveview_content(html)
            # Observability fold (#1907): the WS bespoke path emitted the DJE-053
            # warning + an ``_emit_full_html_update`` signal on this no-patch branch
            # (websocket.py:4215-4269 / 4091 for force). ``force_full_html`` is the
            # reason when the handler explicitly forced HTML (``patches`` was nulled
            # by the ``force_html`` guard above); otherwise it is ``first_render``
            # (version <= 1, a benign first render → DEBUG log) or ``no_patches``
            # (version > 1, a real VDOM diff failure → the DJE-053 WARNING). The hook
            # keys DJE-053 on ``reason == "no_patches" and version > 1``. A
            # ``static_render`` view keeps no baseline by design (#3626): its full
            # frame is ``static_render``, not a diff failure, and warns nothing.
            from djust._internal.render.static_render import is_static_render

            _reason = (
                "force_full_html"
                if force_html is True
                else (
                    "first_render"
                    if version <= 1
                    else ("static_render" if is_static_render(view) else "no_patches")
                )
            )
            # #1908 item 2: the bespoke ``no_patches`` ``_emit_full_html_update`` carried
            # a ``context_snapshot`` built from the ``get_context_data()`` dict it had in
            # hand (it called ``get_context_data()`` once and reused the result for both
            # render + snapshot). The runtime render path computes context INSIDE
            # ``render_with_diff`` and does not surface it, so the snapshot was None.
            #
            # Re-capture it ONLY when DEBUG (the only consumer of the signal's snapshot is
            # dev tooling) AND only on the ``no_patches`` reason (the one the bespoke path
            # snapshotted). The DEBUG gate is load-bearing for the PRODUCTION
            # byte-identical guarantee: it confines the extra ``get_context_data()`` call
            # to dev, so production never double-calls it (no behavior change, no cost).
            # Thread it to ``on_render_emitted`` via ``context``.
            from django.conf import settings as _dj_settings

            _ctx_snapshot: Optional[Dict[str, Any]] = None
            if (
                _reason == "no_patches"
                and getattr(_dj_settings, "DEBUG", False)
                and hasattr(view, "get_context_data")
            ):
                try:
                    from .sync_turn import sync_step

                    _ctx_snapshot = await sync_to_async(
                        sync_step(view, "render", view.get_context_data)
                    )()
                except Exception:  # noqa: BLE001 — snapshot is best-effort DEBUG metadata
                    _ctx_snapshot = None
            _on_render = getattr(self.transport, "on_render_emitted", None)
            if _on_render is not None:
                _on_render(
                    view,
                    reason=_reason,
                    version=version,
                    event_name=event_name,
                    html=html,
                    context=_ctx_snapshot,
                )
            msg = {
                "html": html,
                "version": wire_version,
                "event_name": event_name,
                "source": "event",
            }
            if cache_request_id:
                msg["cache_request_id"] = cache_request_id
            if should_reset_form:
                msg["reset_form"] = True
            if has_async:
                msg["async_pending"] = True
            if event_ref is not None:
                msg["ref"] = event_ref
            await self._send_render_frame(
                _send_event_frame(msg, fallback_reason=_reason, patch_bytes=0)
            )

        # The frame carried every queued effect; this sends what could not
        # ride it (a refused contract manifest).
        await self._flush_all_pending("event")

    async def _send_render_frame(
        self, frame: Dict[str, Any], *views: Any, finish: bool = True
    ) -> None:
        """Attach a fresh public owner snapshot to this render, not a side frame.

        Receivers must install it only when applying the associated DOM update.
        Mount-path identity is separate from an embedded frame's child view_id.
        No owner objects or mutable manifests are cached between renders.
        """
        from djust._internal.transport.parameter_metadata import parameter_contract_manifest

        try:
            manifest = parameter_contract_manifest(self.view_instance)
        except Exception:  # noqa: BLE001 — never send a DOM update with invalid contracts
            logger.warning("Render parameter contracts unavailable")
            await self.transport.send_error(
                "Render parameter contracts unavailable.", code="render_error"
            )
            return
        if manifest is not None or self._parameter_contracts_active:
            frame["parameter_contracts"] = manifest
            frame["parameter_contract_view"] = self._parameter_contract_view
            # Keep emitting explicit clears until remount: omission must not
            # revive a client's pre-clear contracts during deferred delivery.
            self._parameter_contracts_active = True
        await self._send_render(frame, *views, finish=finish)

    def _stamp_event_frame(
        self,
        view: Any,
        frame: Dict[str, Any],
        *,
        event_name: str,
        event_ref: Optional[int],
        render_ms: float,
        scope: Optional[str] = None,
        fallback_reason: Optional[str] = None,
        patch_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Stamp the render duration (+ ADR-032 ``scope`` and #4521 debug timing
        metadata) and invoke the DEBUG ``on_event_frame`` fold (#1908) in place,
        then return the frame for ``transport.send``. Every internal ``_timing_*``
        marker is ALWAYS popped before the frame leaves, so none can leak onto the wire."""
        frame["_timing_render_ms"] = render_ms
        if scope is not None:
            frame["_timing_scope"] = scope
        if fallback_reason is not None:
            frame["_timing_fallback_reason"] = fallback_reason
        if patch_bytes is not None:
            frame["_timing_patch_bytes"] = patch_bytes
        _hook = getattr(self.transport, "on_event_frame", None)
        if _hook is not None:
            _hook(
                view,
                frame,
                event_name=event_name,
                event_ref=event_ref,
            )
        frame.pop("_timing_render_ms", None)
        frame.pop("_timing_scope", None)
        frame.pop("_timing_fallback_reason", None)
        frame.pop("_timing_patch_bytes", None)
        return frame

    @staticmethod
    def _keep_event_snapshot(
        view: Any,
        post_assigns: Optional[Dict[str, Any]],
        objects: Optional[Dict[str, Any]],
        has_async: bool,
    ) -> None:
        """Keep this event turn's post snapshot as the next one's pre snapshot
        (``_snapshot_reuse``), or forget any: no snapshot was taken, or the turn
        started background work that will change the view."""
        from djust._internal.state import snapshot_reuse as _snapshot_reuse

        if post_assigns is None or objects is None or has_async:
            _snapshot_reuse.drop(view)
        else:
            _snapshot_reuse.keep(view, post_assigns, objects)

    async def _render_scoped_component(
        self, view: Any, component: Any
    ) -> Optional[Tuple[str, str, int]]:
        """ADR-032 D1(d)(e) + D3: render ONE bound component and splice its
        subtree into the view's VDOM.

        Returns the ``render_with_diff`` triple ``(html, patches_json,
        version)`` — ``html`` is the page as the patched tree serialises, so
        recovery is armed with current markup (D4) — or ``None`` when any
        gate fails, in which case the caller takes today's page render in the
        same event (D6: not an error, DEBUG-logged).

        Gates beyond the caller's "only this slot changed":
        * the view's template is component-opaque for it (D2, cached);
        * no pending push events, the default HTML renderer (ADR-019:
          another renderer owns its own frame shape) — the callers have
          already read ``_force_full_html``;
        * the Rust view exists and finds exactly one node for the component.
        """
        rust_view = getattr(view, "_rust_view", None)
        patch = getattr(rust_view, "patch_component_subtree", None)
        if patch is None:
            return None
        # (``_force_full_html`` is read by both callers before they get here.)
        has_pending = getattr(view, "_has_pending", None)
        if callable(has_pending) and has_pending("push_event"):
            return None
        if getattr(view, "_djust_renderer", None) is not None:
            return None
        name = component.component_id
        if not _view_is_component_opaque(view, name):
            return None
        try:
            # Verify, do not predict: the page is exact only if nothing the
            # template can read changed besides the component — including
            # values DERIVED from it elsewhere on the view.
            from .sync_turn import sync_step

            from .mixins.rust_bridge import request_scoped_data_changed

            # The producer runs inside ``sync_step`` below, with the processor check
            # (#3996), so the sync-turn wrapper scopes both (the one-producer pin).
            produce_context = view.get_context_data

            def changed_besides() -> Tuple[Dict[str, Any], Optional[str]]:
                context = produce_context()
                reason = _context_changed_besides(view, context, name)
                if reason is None:
                    # A context processor's value is not in ``context`` and is
                    # not view state, so the check above did not compare it
                    # (#3996). A changed one must render: the scoped patch
                    # would leave the node that reads it stale. Processors can
                    # query, so this runs in the same step as the context.
                    reason = request_scoped_data_changed(view, context)
                return context, reason

            context, reason = await sync_to_async(sync_step(view, "render", changed_besides))()
            if reason is not None:
                logger.debug("Scoped render of %r: %r changed too; full render", name, reason)
                return None
            html = await sync_to_async(sync_step(component, "render", component.render))()
            # Component-sized parse + diff; runs inline on the event loop like
            # the JSON decode of the patches. Route a large component through
            # ``sync_to_async`` before making it larger.
            result = patch(name, html)
        except Exception as exc:  # noqa: BLE001 — D6: fall back to the full render
            from djust._internal.exposure.diagnostics import log_failure

            # get_context_data and the component's template are application code.
            log_failure(
                logger,
                exc,
                "Scoped render of component %r failed; full render",
                name,
                level="debug",
                traceback=True,
            )
            return None
        if result is None:
            logger.debug("Scoped render of component %r not exact; full render", name)
            return None
        # The slot is now in step with the Rust state (D3 sets it), so the
        # next sync starts from the same baseline a full render leaves — the
        # component's fingerprint included, so it is not re-sent unchanged.
        view._changed_keys = None
        try:
            from .change_detection import deep_digest

            view._prev_context_fingerprints[name] = deep_digest(context[name])[0]
        except Exception:  # noqa: BLE001 — bookkeeping; a miss only costs a re-sync
            pass
        from .observability.tracing import record_diff

        timing = getattr(rust_view, "get_render_timing", None)
        if timing is not None:
            view._rust_render_timing = timing()
            record_diff(view._rust_render_timing)
        html_out, patches_json, version = result
        # No page render follows a scoped patch: nothing will take the
        # processor outputs the check recorded, so they are dropped here.
        _drop_processor_replay(view)
        return (str(html_out), str(patches_json), int(version))

    async def _send_scoped_patch_frame(
        self,
        view: Any,
        triple: Tuple[str, str, int],
        render_ms: float,
        *,
        event_name: str,
        event_ref: Optional[int],
        async_batch: Optional["AsyncBatch"] = None,
        snapshot_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit the ``patch`` frame for a scoped render on the component
        dispatch path — the same shape ``_render_and_send`` emits (D4), with
        the wire version stamped from the page markup so recovery is current.
        ``snapshot_fields`` is an explicit view's refreshed client snapshot
        (#3231)."""
        html, patches, version = triple
        wire_version = self.transport.next_client_version(html, version)
        msg: Dict[str, Any] = {
            "patches": fast_json_loads(patches) if isinstance(patches, str) else patches,
            "version": wire_version,
            "event_name": event_name,
            "source": "event",
        }
        if event_ref is not None:
            msg["ref"] = event_ref
        if async_batch is not None:
            msg.update(async_batch.fields())
        if snapshot_fields:
            msg.update(snapshot_fields)
        await self._send_render_frame(
            self._stamp_event_frame(
                view,
                msg,
                event_name=event_name,
                event_ref=event_ref,
                render_ms=render_ms,
                scope="component",
            )
        )

    # ------------------------------------------------------------------ #
    # #3658 (TC9): one ``render`` frame per turn result. The queued effects
    # (push events, flash, page metadata, layout, navigation) of the view(s)
    # ride in its ``effects`` list, drained once in the canonical order
    # (``djust._internal.render.render_frame``). After the frame the ``defer()`` callbacks
    # run; whatever they queued goes out in one effects-only frame
    # (``source: "deferred"``).
    # ------------------------------------------------------------------ #

    def _effect_views(self, views: Tuple[Any, ...]) -> Tuple[Any, ...]:
        return views if views else (self.view_instance,)

    async def _send_render(self, frame: Dict[str, Any], *views: Any, finish: bool = True) -> None:
        """Send ``frame`` as a ``render`` frame carrying the queued effects.

        ``frame`` holds the frame's fields (a legacy ``type`` key, if any, is
        dropped). ``views`` are drained root first (default: the root view).
        ``finish`` runs the ``defer()`` callbacks and sends their effects.
        """
        from djust._internal.render.render_frame import (
            adrain_effects,
            raise_collected,
            render_frame,
        )

        fields = {k: v for k, v in frame.items() if k != "type"}
        fields.pop("effects", None)
        errors: List[BaseException] = []
        effects = list(frame.get("effects") or []) + await adrain_effects(
            *self._effect_views(views), errors=errors
        )
        await self.transport.send(render_frame(effects=effects, **fields))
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

        Nothing is sent when nothing is queued. ``kinds`` limits the drain
        (``flush_push_events()`` sends only ``push_event``). Returns whether
        a frame was sent.
        """
        from djust._internal.render.render_frame import (
            adrain_effects,
            raise_collected,
            render_frame,
        )

        errors: List[BaseException] = []
        effects = await adrain_effects(*self._effect_views(views), kinds=kinds, errors=errors)
        if effects:
            await self.transport.send(render_frame(source=source, effects=effects))
        raise_collected(errors)
        return bool(effects)

    async def _send_navigate(self, to: str) -> None:
        """A refused mount: one ``render`` frame whose one effect navigates to ``to``."""
        from djust._internal.render.render_frame import render_frame

        await self.transport.send(
            render_frame(source="mount", effects=[{"kind": "navigate", "to": to}])
        )

    async def _finish_turn_effects(self) -> None:
        """Run the ``defer()`` callbacks, then send what they queued (§2.4)."""
        await self._flush_deferred()
        await self._send_effects("deferred")

    async def _flush_all_pending(self, source: str = "deferred", *views: Any) -> None:
        """End a turn that sent no ``render`` frame of its own.

        Sends the queued effects (if any) as one effects-only frame tagged
        ``source``, then runs the ``defer()`` callbacks and sends their
        effects. After a ``render`` frame this is a no-op unless something
        queued more in between.
        """
        await self._send_effects(source, *views)
        await self._finish_turn_effects()

    async def _flush_deferred(self) -> None:
        """Run ``self.defer(...)`` callbacks. Errors are logged and
        suppressed so deferred-callback bugs cannot break the wire.
        """
        view = self.view_instance
        if not view or not hasattr(view, "_drain_deferred"):
            return
        callbacks = view._drain_deferred()
        if not isinstance(callbacks, list) or not callbacks:
            return
        for callback, args, kwargs in callbacks:
            try:
                result = callback(*args, **kwargs)
                if inspect.iscoroutine(result):
                    await result
            except Exception as exc:
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "[djust runtime] Deferred callback %s on %s raised; continuing",
                    getattr(callback, "__qualname__", repr(callback)),
                    view.__class__.__name__,
                    level="warning",
                    traceback=True,
                )
