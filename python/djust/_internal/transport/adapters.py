"""Transport Protocol and WSConsumerTransport / SSESessionTransport adapters (#4530)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from djust._internal.transport.save_executor import (  # noqa: F401
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    ConnectionRateLimiter,
    ContextManager,
    Dict,
    EVENT_STATE_SAVE_TIMEOUT_S,
    ExplicitSaveDeferred,
    LateSaveDropped,
    List,
    MappingProxyType,
    Optional,
    PROTOCOL_VERSION,
    Protocol,
    RuntimeTurnPort,
    SHUTDOWN_FLUSH_DEADLINE_S,
    ThreadPoolExecutor,
    Tuple,
    Turn,
    Union,
    _DOCUMENT_HEAD_RE,
    _DOCUMENT_TITLE_RE,
    _EXPLICIT_MAX_DEFERRALS,
    _EXPLICIT_SAVE_DEFERRED_MESSAGE,
    _FLUSH_REQUEST_LOCK_WAIT_S,
    _LIVE_FLUSHES,
    _REFUSALS_BEFORE_FORGET,
    _SAVE_NEVER_STARTED,
    _SAVE_POOL_SIZE,
    _SAVE_START_TIMEOUT_S,
    _STATE_FLUSH_LOCK_WAIT_S,
    _STATE_FLUSH_RETRY_S,
    _SaveExecutor,
    _TurnLockBusy,
    _UNSAVED_NOTICE_MESSAGE,
    _UNSAVED_RUNTIMES,
    _WorkReleased,
    _abandon_failed_turn,
    _await_save,
    _call_handler,
    _close_old_connections_quietly,
    _detach_from_finished_request,
    _diagnostics_policy_allows,
    _discard_turn_effects,
    _drop_processor_replay,
    _groups_of_other_views,
    _head_title_inner,
    _in_request_scoped_executor,
    _is_refusal,
    _leave_request_executors,
    _load_and_name_flush_group,
    _log_unobserved_save_failure,
    _mints_no_client_snapshot,
    _mount_tenant_scope,
    _per_turn,
    _queued_title,
    _request_save_executor,
    _run_explicit_save,
    _run_with_connection_hygiene,
    _runtime_diagnostic_scope,
    _safe_error,
    _save_executor,
    _save_executor_lock,
    _save_running_for,
    _save_session_writes,
    _save_session_writes_unless,
    _save_started_at,
    _session_row_gone,
    _shared_render,
    _spawn_save,
    _state_jitter,
    _store_session_writes_sync,
    _tenant_context,
    _title_value,
    _turn_session,
    _unless_released,
    _unmount_on_failure,
    _validate_event_security,
    _view_document_source,
    apply_restored_state,
    asyncio,
    attribute_names,
    call_async_result,
    call_hook,
    collections,
    contextlib,
    contextvars,
    current_turn,
    document_title,
    event_error_ref,
    explicit_state_save_timeout,
    fast_json_loads,
    flush_unsaved_states,
    get_handler_coerce_setting,
    handle_exception,
    hashlib,
    inspect,
    join_listen_channels,
    join_view_push_group,
    leave_consumer_view_groups,
    logger,
    logging,
    maybe_start_tick_task,
    navigation_title,
    navigation_title_variables,
    os,
    re,
    rows_written,
    run_handle_params,
    run_turn,
    runtime_checkable,
    sanitize_for_log,
    snapshot_delivers_nothing,
    store_turn_session_writes,
    sync_reports_render_needed,
    sync_to_async,
    sys,
    take_consumer_view_groups,
    template_source,
    threading,
    time,
    unquote,
    urlsplit,
    validate_handler_params,
    validated_call_arguments,
    view_groups_of,
    weakref,
    wraps,
    writes_by,
)
from djust._internal.transport.component_scope import (  # noqa: F401
    _BACKLOG_POLL_S,
    _CHILDLESS_TAG_LIBRARIES,
    _COMPONENT_SLOT_PREFIX,
    _DJUST_LIBRARY_MODULES,
    _LIBRARY_RENDERED_TEMPLATES,
    _LIBRARY_UNSCANNED_TAGS,
    _LOAD_TAG_RE,
    _SHELL_SCAN_MAX_TEMPLATES,
    _TEMPLATE_REF_RE,
    _TEMPLATE_TOKEN_RE,
    _UNRESOLVED_TEMPLATE_RE,
    _class_decorator_metadata,
    _context_changed_besides,
    _derive_missing_principal,
    _explicit_descendant,
    _library_is_childless,
    _library_rendered_templates,
    _owned_descendants,
    _page_shell_may_register_children,
    _project_childless_libraries,
    _public_decorator_metadata,
    _reconstruct_explicit_page_shell,
    _release_failed_view,
    _scoped_component_for,
    _source_childless_loads,
    _source_may_register_children,
    _still_owned,
    _take_form_reset,
    _template_file_source,
    _template_is_component_opaque,
    _templates_may_register_children,
    _unloaded_tags_may_mount_children,
    _view_is_component_opaque,
)

if TYPE_CHECKING:
    pass


@runtime_checkable
class Transport(Protocol):
    """Wire-level transport for a mounted LiveView session.

    Implementations: :class:`WSConsumerTransport`, :class:`SSESessionTransport`.

    The runtime requires only this minimal surface — ``send`` for ordinary
    frames, ``send_error`` for error envelopes, ``close`` for forced
    disconnect, plus ``session_id`` and ``client_ip`` for observability and
    rate-limiting. The ``websocket_utils._validate_event_security`` helper
    already calls ``send_error`` and ``close`` on its first argument; the
    same shape works for both WS and SSE.
    """

    @property
    def session_id(self) -> str:
        """Stable per-session identifier (for observability + rate-limiting)."""

    @property
    def client_ip(self) -> Optional[str]:
        """Resolved client IP, or ``None`` when unavailable."""

    @property
    def holds_view(self) -> bool:
        """Whether this process keeps the view between the connection's turns.

        True for WebSocket and SSE: the next turn finds the same view object,
        so its state need not be read back from storage. The HTTP fallback is
        not a transport of this protocol; it rebuilds the view per request.
        :func:`djust._save_policy.save_mode` reads it; a transport that does
        not define it is taken to hold nothing.
        """
        return False

    async def send(self, data: Dict[str, Any]) -> None:
        """Send an ordinary outbound frame to the client."""

    async def send_error(self, error: str, **kwargs: Any) -> None:
        """Send an error envelope to the client."""

    async def close(self, code: int = 1000) -> None:
        """Force-disconnect the transport with the given close ``code``."""

    def next_client_version(self, html: Optional[str], rust_version: int) -> int:
        """Return the wire ``version`` to stamp on a client-CHECKED render frame.

        Client-checked frames (``patch`` / ``html_update``) are validated by the
        client's ``clientVdomVersion === data.version - 1`` rule, so their version
        must come from the SAME monotonic source as ``mount`` / ``event`` for that
        transport — never the raw Rust render counter (#1858, the #1788
        parallel-path twin).

        - WS: returns ``consumer._next_version_armed(html)`` — the per-connection
          counter that ``_mount_page`` / ``handle_event`` use, AND arms
          ``request_html`` recovery to that version (#1788 / #1817).
        - SSE: returns ``rust_version`` unchanged (SSE has no consumer counter;
          its existing behavior is preserved).
        """

    def build_request(self) -> Optional[Any]:
        """Return the transport's real Django request, or ``None`` to synthesize.

        SSE-backed runtimes hold the REAL HTTP request that established the
        stream (with its authenticated ``request.user``, ``request.session``,
        cookies, and path). The pre-mount auth sequence
        (``run_pre_mount_auth`` → ``check_view_auth``) and the post-mount
        object-permission check (``enforce_object_permission``) all read
        ``request.user`` / ``get_object()`` off this request, so the runtime
        MUST mount against it — synthesizing a userless ``RequestFactory``
        request would deny every authenticated SSE view (#1887, ADR-022 Iter 1).

        - SSE: returns the real request captured at stream-GET.
        - WS: returns ``None`` — the runtime synthesizes from ``self.scope``
          (which carries the authenticated ``user`` + ``session``) as before.
        """
        return None

    async def on_view_mounted(self, view_instance: Any) -> None:
        """Stamp transport-specific identity + post-mount setup on the freshly-mounted view.

        Called by ``dispatch_mount`` once ``self.view_instance`` is set and the
        pre-mount auth sequence + on_mount hooks have admitted it, so a
        transport can attach its own back-references the way the legacy bespoke
        mount paths did. SSE stamps ``_sse_session_id`` / ``_sse_session`` (used
        for introspection + limits) and the real query string, and joins its
        view's channel to the server-push view group and the class-level NOTIFY
        groups (#3885). WS performs the post-mount channel-layer wiring (server-push view group,
        db_notify groups; the presence group is joined later, after mount(), by
        ``on_mount_render_ready`` — #3202), the periodic ``_tick_task`` start,
        and the real-scope path/query-string stamps (ADR-022
        Iter 3 Phase 3.3b, Finding B residual). Async because the WS impl awaits
        ``channel_layer.group_add(...)``. Behavior-preserving extension hook — the
        runtime stays wire-blind (#1887, ADR-022 Iter 1 / #1919, ADR-022 Iter 3).
        """

    def on_handler_timing(self, view: Any, event_name: str, duration_ms: float) -> None:
        """Record per-handler execution time for percentile telemetry.

        ADR-022 Iter 2 Phase 2.3b (#1907, THE FLIP). The WS bespoke event handler
        recorded the handler duration via ``observability.timings.record_handler_timing``
        in TWO spots — the component path (websocket.py:3498) and the view path
        (websocket.py:3645) — right after the handler call. Once Phase 2.3b routes
        WS events through ``dispatch_event``, that telemetry must keep flowing, so
        the runtime calls this hook after the handler completes on the single-view
        render path (the component path's own port keeps its inline recording).

        - WS: forwards to ``record_handler_timing`` (the same global percentile
          registry the bespoke path populated), so a runtime-routed WS event keeps
          feeding ``djust_audit`` / debug-panel handler-timing stats.
        - SSE: a no-op — the legacy SSE event path never recorded handler timing,
          so adding it here would be a behavior change for SSE; kept WS-scoped.

        Best-effort by contract: implementations MUST swallow their own errors
        (telemetry must never disturb the event turn).
        """

    def on_render_emitted(
        self,
        view: Any,
        *,
        reason: str,
        version: int,
        event_name: Optional[str],
        html: Optional[str] = None,
        patch_count: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit the per-render observability the WS bespoke render branch owned.

        ``context`` (#1908 item 2): the rendered ``get_context_data()`` dict, when
        the caller has it in hand on the ``no_patches`` branch, so the WS impl can
        build the ``context_snapshot`` the bespoke ``_emit_full_html_update`` carried
        for the ``no_patches`` reason. DEBUG-tooling-only metadata — ``None`` on
        every other reason and on transports/callers that do not surface it (the
        signal's load-bearing fields are ``reason`` / ``version`` / ``event_name`` /
        ``html_size``, all unaffected).

        ADR-022 Iter 2 Phase 2.3b (#1907, THE FLIP). Called by ``_render_and_send``
        whenever a SINGLE-VIEW event render falls into the full-HTML (no-patch)
        branch — i.e. the runtime is about to emit an ``html_update`` instead of a
        ``patch`` because there were no VDOM patches, the view forced full HTML, or
        patch-compression discarded the patches. The WS bespoke handler emitted two
        things here that the runtime ``_render_and_send`` did not:

          1. The **DJE-053 ``logger.warning``** (websocket.py:4215-4237): a
             user-facing diagnostic warning when an event with an established VDOM
             baseline (``version > 1``) falls back to full HTML — it tells the
             developer their event listeners + DOM state may be lost and points at
             the dj-root / push_event / system-check remedies. This is the ONE
             residual that is production-visible (not DEBUG-gated) and MUST SURVIVE
             the flip (#1079). ``reason == "first_render"`` (``version <= 1``) emits
             a DEBUG log instead, matching the WS ``else`` branch (websocket.py:4239).
          2. The **``_emit_full_html_update`` signal** (websocket.py:4254 +
             3962/4074/4091/4129): a transport-agnostic observability signal the
             debug tooling subscribes to, carrying the reason
             (``first_render`` / ``no_patches`` / ``force_full_html`` /
             ``patch_compression``) + a context snapshot (for ``no_patches``).

        ``reason`` is one of ``first_render`` / ``no_patches`` / ``force_full_html``
        / ``patch_compression`` / ``static_render`` (a ``static_render`` view's
        full frame, #3626; no DJE-053). ``version`` is the RAW Rust render counter (NOT the
        wire version) — the DJE-053 gate keys on ``version > 1`` to distinguish a
        true first render from a diff failure, mirroring websocket.py:4215.

        - WS: emits the DJE-053 warning + the ``_emit_full_html_update`` signal
          verbatim (single source — the bespoke call sites are deleted by the flip).
        - SSE: a no-op — SSE has no debug-panel signal subscriber and the legacy SSE
          render path emitted neither, so this is WS-scoped (zero SSE behavior
          change).

        Best-effort by contract: implementations MUST swallow their own errors.
        Not called on the patch branch (patches emitted → no full-HTML fallback) nor
        the noop / skip-render branch (no render at all).
        """

    def on_event_frame(
        self,
        view: Any,
        frame: Dict[str, Any],
        *,
        event_name: Optional[str],
        event_ref: Optional[int] = None,
    ) -> None:
        """Decorate an outbound EVENT render frame with the DEBUG residuals (#1908).

        Called by ``_render_and_send`` for EVERY ``patch`` / ``html_update`` frame it
        emits on a user-event turn — IN-PLACE, just before ``transport.send(frame)``.
        Folds the three DEBUG-only / cosmetic residuals the bespoke WS ``_send_update``
        owned that the runtime render path (which sends via ``transport.send``
        directly) dropped after THE FLIP (#1907):

          1. the per-event ``_debug`` panel payload (DEBUG-
             gated) + the top-level ``timing`` / ``performance`` fields (gated on
             ``_should_expose_timing()`` = DEBUG or ``DJUST_EXPOSE_TIMING``); and
          3. the ``_current_event_name`` / ``_current_event_ref`` consumer attrs the
             bespoke handler set for its no-arg ``_dispatch_async_work()`` (cosmetic
             parity for any out-of-band consumer reader).

        PRODUCTION is byte-identical: all attached fields are DEBUG/timing-gated, so a
        prod-mode frame is unchanged (matching the bespoke path, where both were also
        absent in prod).

        - WS: attaches the gated ``_debug`` + ``timing`` / ``performance`` (verbatim
          ``_attach_debug_payload`` + ``_should_expose_timing`` shape from the deleted
          bespoke ``_send_update``) and stamps the consumer event attrs.
        - SSE / partial test transports: not implemented → the runtime's defensive
          ``getattr`` makes the call a no-op (SSE has no debug panel; zero change).

        Best-effort by contract: implementations MUST swallow their own errors — a
        debug-decoration failure must never break the event turn.
        """

    def event_context(self, view: Any) -> "contextlib.AbstractAsyncContextManager[None]":
        """Async context manager wrapping a single event handler+render turn.

        Establishes (on enter) and tears down (in ``finally``) the per-event
        serialization + observability scope that the WS bespoke event handler
        owns today, so a WS event routed through the runtime in the Phase 2.3
        final flip serializes against the WS-only tick / server-push / db-notify
        render loops IDENTICALLY (the #560 version-interleave guard).

        The runtime CANNOT own this lock: the render serialization is
        consumer-owned (``LiveViewConsumer._render_lock`` websocket.py:619 +
        ``_processing_user_event`` :622) and SHARED with the ``_run_tick`` /
        ``server_push`` / ``db_notify`` loops. A runtime-local lock would be a
        DIFFERENT object and could not serialize against ticks. So the WS
        transport BORROWS the consumer's existing lock via this hook (it does
        NOT create a new one); the dead runtime-local ``_render_lock`` is gone.

        - WS: ``await consumer._render_lock.acquire()``; set
          ``consumer._processing_user_event = True``; set the #1677 origin-channel
          contextvar; start a ``PerformanceTracker`` + the SQL ``capture_for_event``
          observability scope. On exit (``finally``): reset the origin token, clear
          ``_processing_user_event``, RELEASE the borrowed lock, stop the SQL
          capture + clear the tracker. Mirrors websocket.py:3393-3400 / 3150-3154
          (enter) and websocket.py:4311-4313 (exit).
        - SSE: holds the session render lock so event/background results cannot
          race with another POST replacing the page.
        """
        return contextlib.nullcontext()

    async def explicit_event_request(self, view: Any) -> Any:
        """Return a fresh trusted event request; unsupported transports fail closed."""
        raise NotImplementedError("Explicit event requests are not supported")

    # ------------------------------------------------------------------ #
    # Mount hooks (ADR-022 Iter 3 Phase 3.2, #1915)
    #
    # Phase 3.3a (#1917) wired these hooks into ``dispatch_mount``; Phase 3.3b
    # (#1919) routed WS mounts through it. ``LiveViewConsumer.RUNTIME_OWNED_VERBS``
    # includes "mount", and ``_mount_page`` delegates direct callers to the
    # same runtime path. WS implements consumer-specific behavior; SSE keeps
    # its no-op / raw-version behavior.
    # ------------------------------------------------------------------ #

    def on_view_instantiated(self, view: Any) -> None:
        """Stamp transport back-references on a freshly-instantiated view.

        ADR-022 Iter 3 Phase 3.2 (#1915, Finding B — ``view_instance``
        ownership INVERTS at mount: url_change/event mirror consumer→runtime,
        but mount CREATES the view, so every WS-only consumer attr that the
        bespoke ``_mount_page`` stamped right after instantiation must move
        into a transport hook that writes onto the consumer during the runtime
        mount). Called by ``dispatch_mount`` (Phase 3.3a) immediately after the
        view is instantiated, BEFORE auth / mount / render.

        - WS: sets ``view._ws_consumer`` (streaming support, websocket.py:2128),
          registers the view in the observability
          registry (websocket.py:2161-2167), and stashes the validated
          ``view._websocket_host`` / ``_websocket_secure`` (websocket.py:2268-2270).
        - SSE: a no-op — SSE has no consumer to back-reference; its identity
          stamp already lands in :meth:`on_view_mounted`.

        Live in ``dispatch_mount`` since Phase 3.3a (#1917), including WS
        mounts since Phase 3.3b (#1919).
        """

    def next_mount_version(self, html: Optional[str], rust_version: int = 1) -> int:
        """Return the wire ``version`` to stamp on the MOUNT frame.

        ADR-022 Iter 3 Phase 3.2 (#1915, Finding C). Mount ESTABLISHES the client
        VDOM baseline — it must NOT arm ``request_html`` recovery (a fresh mount
        has no prior frame to recover to). This is distinct from
        :meth:`next_client_version`, which arms recovery (``_next_version_armed``)
        because it stamps render-SEND frames (patch / html_update). The mount
        frame is client-checked too (the client sets ``clientVdomVersion =
        data.version`` on mount, ``static/djust/src/03-websocket.js:382``), so the
        version MUST come from the SAME monotonic per-connection source as
        ``event`` — just WITHOUT the recovery arm.

        ``rust_version`` is the raw ``render_with_diff()`` version (SSE's source);
        it mirrors :meth:`next_client_version`'s second arg so the runtime can hand
        every transport the same inputs. WS ignores it (returns the consumer
        counter); SSE returns it unchanged. The default preserves compatibility
        with single-argument callers.

        - WS: returns ``consumer._next_version()`` — the no-arm counter the
          mount path uses. It does NOT call
          ``_next_version_armed`` / ``_arm_recovery``, so ``_recovery_html`` stays
          ``None`` after a mount.
        - SSE: returns ``rust_version`` (the raw Rust ``render_with_diff()``
          version the runtime stamped inline before Phase 3.3a) — SSE has no
          consumer counter (the #1788 unification never reached SSE); ``html`` is
          accepted for signature parity and ignored.

        Wired into ``dispatch_mount`` (Phase 3.3a). The Protocol default raises so
        a transport that participates in mounts MUST override it.
        """
        raise NotImplementedError("next_mount_version is transport-specific.")

    async def on_mount_render_ready(self, view: Any, html: Optional[str]) -> Optional[str]:
        """Post-render mount hook: sticky preservation + ``sticky_hold`` frame.

        ADR-022 Iter 3 Phase 3.2 (#1915, Finding B residual). Called by
        ``dispatch_mount`` (Phase 3.3a) AFTER the initial render produced ``html``
        but BEFORE the mount frame is sent, so a transport can adjust the
        outgoing HTML and/or emit pre-mount frames. Returns the (possibly
        adjusted) HTML the caller should use for the mount frame.

        - WS: on the ``live_redirect`` path (when the consumer staged a
          ``_sticky_preserved`` dict), keeps the survivors the destination's
          ``{% live_render %}`` tags re-registered, discards the rest, and emits the
          ``sticky_hold`` frame BEFORE the mount frame so the client's
          ``reattachStickyAfterMount`` reconciliation is authoritative
          (websocket.py:2080-2082 reset + 2836-2903 emit). Returns ``html``
          unchanged (sticky preservation adjusts registration + emits a frame,
          not the mount HTML).
        - SSE: returns ``html`` unchanged (no sticky / live_redirect surface).

        Live in ``dispatch_mount`` since Phase 3.3a (#1917); WS sticky
        preservation runs here since the Phase 3.3b mount flip (#1919).
        """
        return html

    async def finalize_mount_auth(self, view: Any, verdict: Any) -> None:
        """Apply the transport-level finalization of a BLOCKING mount-auth verdict.

        ADR-022 Iter 3 Phase 3.2 (#1915, Finding E — auth verdict→frame drift).
        The runtime's ``_check_auth`` / ``run_on_mount_hooks`` paths already SEND
        the verdict frame in the runtime's shape (``{type:error, error:...}`` for
        a permission denial, ``{type:navigate, to:...}`` for a login/hook
        redirect) and clear ``view_instance``. The runtime's
        ``_finalize_mount_auth`` invokes this hook to apply the WS-specific
        socket ``close(4403)`` after sending the verdict frame.

        ``verdict`` is a marker describing the kind of block. The two redirect
        verdicts (login-redirect at websocket.py:2347-2370 and the
        ``run_on_mount_hooks`` redirect at 2389-2400) MUST gate the close on
        ``not consumer._mounting_in_batch`` — a batched login-required view
        reports as ``navigate[]`` and closing would kill the shared socket's
        sibling mounts (#291 / #1780; ``test_ws_auth_close_socket.py`` is the
        net). A permission denial (websocket.py:2344-2346) closes unconditionally
        in the WS bespoke path.

        - WS: ``await consumer.close(code=4403)``, gated on
          ``not consumer._mounting_in_batch`` for the redirect verdicts (the
          ``_mounting_in_batch`` flag is exposed via :attr:`mounting_in_batch`).
        - SSE: no socket close — SSE has no persistent socket to drop; the
          verdict frame (error / navigate) the runtime already sent is the
          SSE-side finalization. A no-op here.

        Wired through ``_finalize_mount_auth`` in Phase 3.3a (#1917); live WS
        mounts use it since the Phase 3.3b mount flip (#1919).
        """

    @property
    def mounting_in_batch(self) -> bool:
        """Whether this transport is mid-``mount_batch`` on a shared socket.

        ADR-022 Iter 3 Phase 3.2 (#1915, #291 / #1780). Exposes the consumer's
        ``_mounting_in_batch`` flag through the transport seam so
        :meth:`finalize_mount_auth` can gate the ``close(4403)`` without reaching
        into a WS-specific attr. Default ``False`` (single mount).
        """
        return False


def _joins_presence_group(view: Any) -> bool:
    """Whether a mounted view joins a presence group (#3202).

    Any view with a ``get_presence_key`` does, except one whose only source of
    it is ``TenantMixin`` (tenant-scoped, but with no presence to broadcast):
    reading its key would cost a thread hop per mount for a group nothing
    sends to.
    """
    if not hasattr(view, "get_presence_key"):
        return False
    from djust.presence import PresenceMixin

    if isinstance(view, PresenceMixin):
        return True
    tenant_mixin_module = sys.modules.get("djust.tenants.mixin")
    tenant_mixin = getattr(tenant_mixin_module, "TenantMixin", None)
    if tenant_mixin is not None and isinstance(view, tenant_mixin):
        # Join if any class other than TenantMixin defines get_presence_key,
        # wherever it sits in the MRO (TenantMixin's own calls super()).
        return any(
            "get_presence_key" in vars(klass)
            for klass in type(view).__mro__
            if klass is not tenant_mixin
        )
    return True


class WSConsumerTransport:
    """Transport adapter wrapping ``LiveViewConsumer``.

    Forwards all outbound frames through ``send_json`` so existing client
    JSON-mode behavior is preserved verbatim.
    """

    #: ``Turn.transport`` for turns this transport carries (ADR-044).
    turn_transport = "ws"
    #: The consumer keeps the view between turns (``Transport.holds_view``).
    holds_view = True

    def __init__(self, consumer: Any):
        self._consumer = consumer

    @property
    def mount_turn_source(self) -> Optional[str]:
        """``"navigation"`` while a ``live_redirect_mount`` mounts its destination."""
        return "navigation" if getattr(self._consumer, "_live_redirect_mounting", False) else None

    @property
    def session_id(self) -> str:
        return getattr(self._consumer, "session_id", None) or ""

    @property
    def client_ip(self) -> Optional[str]:
        return getattr(self._consumer, "_client_ip", None)

    # The following pass-throughs let existing helpers (e.g.
    # ``_validate_event_security``) treat the transport interchangeably
    # with the consumer they used to receive directly.
    @property
    def _client_ip(self) -> Optional[str]:
        return self.client_ip

    def turn_lock(self) -> Optional[asyncio.Lock]:
        """The lock every turn of this connection holds while it renders: the
        consumer's render lock (also taken by its ticks and pushes, #560). A
        save-only flush takes it too (``ViewRuntime.flush_state``)."""
        return getattr(self._consumer, "_render_lock", None)

    async def send(self, data: Dict[str, Any]) -> None:
        capture = getattr(self._consumer, "_capture_recovery_contracts", None)
        if callable(capture):
            capture(data)
        await self._consumer.send_json(data)

    async def send_error(self, error: str, **kwargs: Any) -> None:
        await self._consumer.send_error(error, **kwargs)

    async def close(self, code: int = 1000) -> None:
        await self._consumer.close(code=code)

    def next_client_version(self, html: Optional[str], rust_version: int) -> int:
        """Stamp the consumer-owned wire version + arm recovery (#1858 / #1788 / #1817).

        Routes runtime-emitted client-checked frames (``url_change`` patch /
        html_update) through the SAME ``_next_version_armed`` helper ``handle_event``
        uses, so the wire version stays monotonic with the mount baseline and a later
        ``request_html`` recovery serves the matching version. ``html`` MUST be the full
        PRE-STRIP HTML returned by ``render_with_diff()`` (see
        ``LiveViewConsumer._next_version_armed``). ``rust_version`` is ignored on WS.
        """
        return int(self._consumer._next_version_armed(html))

    #: An event turn's page HTML may be left unserialized (``""``): recovery
    #: serializes the committed tree on request (``_deferred_html``).
    defers_recovery_html = True

    def build_request(self) -> Optional[Any]:
        """WS has no captured HTTP request — the runtime synthesizes from
        ``self.scope`` (carrying the authenticated user + session)."""
        return None

    async def join_state_flush_group(self, group: str) -> bool:
        """Join the tab's state flush group (#4164 item 1): a reconnect of the
        same tab elsewhere can then ask this socket to save. False without a
        channel layer. Left at disconnect, with the view's other groups."""
        consumer = self._consumer
        layer = getattr(consumer, "channel_layer", None)
        name = getattr(consumer, "channel_name", None)
        if layer is None or not name:
            return False
        await layer.group_add(group, name)
        joined = consumer.__dict__.setdefault("_djust_state_flush_groups", set())
        joined.add(group)
        return True

    async def on_view_mounted(self, view_instance: Any) -> None:
        """WS post-mount channel-layer wiring + tick + flags (#1919, Finding B residual).

        Verbatim fold of the WS bespoke ``_mount_page`` post-instantiation setup
        block (websocket.py:2148-2217 + the per-mount ``_sticky_auto_reattached``
        reset at websocket.py:2082) that ``dispatch_mount`` did NOT carry pre-flip.
        The runtime calls this hook AFTER instantiation + back-refs AND after the
        pre-mount auth sequence + on_mount hooks have admitted the view, BEFORE
        state restore / mount(). A refused or redirected mount therefore joins no
        channel-layer group. It writes onto the CONSUMER (the runtime→consumer
        ownership direction at mount, Finding B):

          * real-scope path/query-string stamps for path-aware VDOM cache keys
            (websocket.py:2153-2156) — the runtime set ``_websocket_path =
            page_url`` + ``_websocket_query_string = ""``; the WS bespoke path uses
            the handshake ``scope`` values, so overwrite them here for parity;
          * server-push view group join (``view_group_name`` + ``group_add``,
            websocket.py:2172-2174);
          * NOT the presence group: a templated ``presence_key`` reads
            attributes mount() sets, so ``on_mount_render_ready`` joins it
            after mount() / restore (#3202);
          * db_notify group joins for the class-level ``_listen_channels``
            (websocket.py:2190-2200). This runs PRE-mount(), so channels
            ``listen()`` adds in mount() are joined later, by
            ``on_mount_render_ready`` (#2962);
          * periodic tick task start when the subclass overrides ``handle_tick``
            (websocket.py:2202-2208).

        Async because ``channel_layer.group_add`` is a coroutine. Mirrors the
        bespoke try/except envelope shape (a setup failure surfaces the same way
        the bespoke instantiation try/except did — see ``dispatch_mount``'s
        instantiation guard, which wraps this hook's call site is the
        instantiation block; here we keep the per-step ``try/except`` the bespoke
        path used for presence + db_notify).
        """
        consumer = self._consumer

        # Reset the per-mount sticky auto-reattach tracker (websocket.py:2082): each
        # mount starts with an empty set; the template tag pushes ids onto it as it
        # claims survivors. The live_redirect path also resets it before calling the
        # shim (websocket.py:3768), but a plain mount needs the reset too — and this
        # hook fires for EVERY runtime mount, so it is the single source post-flip.
        consumer._sticky_auto_reattached = set()

        # Real-scope path + query string for path-aware VDOM cache keys
        # (websocket.py:2153-2156). The runtime stamped ``page_url`` + ``""``; the
        # WS bespoke path sources these from the handshake ``scope`` so /emails/ and
        # /emails/?sender=1 get separate VDOM caches. Overwrite for parity.
        scope = getattr(consumer, "scope", None) or {}
        view_instance._websocket_path = scope.get("path", "/")
        view_instance._websocket_query_string = scope.get("query_string", b"").decode("utf-8")

        # The dotted view path is the client-supplied frame value
        # (``data["view"]``), stashed on the view by ``dispatch_mount`` as
        # ``_djust_mount_view_path``. The bespoke path keyed the server-push group
        # name on this EXACT string (websocket.py:2172-2174), and external
        # broadcasters (``apush_to_view("app.MyView")``) string-mangle the same
        # value — so they MUST agree byte-for-byte. The consumer also stashes it as
        # ``_view_path`` (websocket.py:2172) for server-push introspection.
        # Join per-view channel group for server-push (websocket.py:2169-2174);
        # shared with the SSE transport (#3885).
        await join_view_push_group(consumer, view_instance)

        # The presence group is joined AFTER mount() / session restore, by
        # ``_join_presence_group`` from ``on_mount_render_ready`` (#3202): a
        # templated ``presence_key`` ("chat:{room}") interpolates attributes
        # mount() sets, so reading it here joined the unformatted group. The
        # groups a previous view joined were left by its teardown
        # (disconnect / live_redirect), so nothing is reset here.

        # Join db_notify groups for every channel the view subscribed to via
        # NotificationMixin.listen() (websocket.py:2186-2200). Addressed
        # per-channel (djust_db_notify_<channel>) so a NOTIFY on one channel never
        # fans out to views listening on another. This runs BEFORE mount(), so it
        # only sees class-level ``_listen_channels``; channels ``listen()`` adds in
        # mount(), on a session restore, or in a later handler are joined by
        # ``_join_listen_channels`` from ``on_mount_render_ready`` and at the end
        # of every event turn (#2962).
        consumer._db_notify_channels = set()
        await self._join_listen_channels(view_instance)

        # Start periodic tick if the subclass overrides handle_tick
        # (websocket.py:2202-2208).
        view_class = type(view_instance)
        maybe_start_tick_task(consumer, view_class)

    async def _join_listen_channels(self, view: Any) -> None:
        """Join the ``djust_db_notify_<channel>`` group for every channel the
        view listens on that this consumer has not joined yet (#2962).

        ``NotificationMixin.listen()`` only records the channel and starts the
        process listener; the group join is transport work. It is idempotent
        (already-joined channels are skipped), so it is safe to call after
        mount() and after every event turn. A join failure is logged and the
        channel is retried on the next call.
        """
        await join_listen_channels(self._consumer, view)

    async def _join_presence_group(self, view: Any) -> None:
        """Join the presence group of the view's FORMATTED presence key (#3202).

        Called from ``on_mount_render_ready``, once mount() (or a session
        restore) has set the attributes a templated ``presence_key``
        interpolates. ``broadcast_to_presence`` sends to the group of
        ``get_presence_key()``, so this must read the key after mount() too.
        The group is recorded in ``consumer._presence_groups`` (a
        ``mount_batch`` can join several; ``_presence_group`` is the latest),
        and ``leave_presence_groups`` discards every one of them on
        disconnect and on a ``live_redirect`` teardown.

        ``get_presence_key`` is application code that may touch the database,
        so it runs on the session's thread. A failure is logged and the
        session joins no presence group.
        """
        from djust.presence import PresenceManager

        if not _joins_presence_group(view):
            return
        consumer = self._consumer
        try:
            from djust.sync_turn import sync_step

            presence_key = await sync_to_async(sync_step(view, "hook", view.get_presence_key))()
            group = PresenceManager.presence_group_name(presence_key)
            joined = getattr(consumer, "_presence_groups", None)
            if not isinstance(joined, set):
                joined = set()
                consumer._presence_groups = joined
            if group not in joined:
                await consumer.channel_layer.group_add(group, consumer.channel_name)
                joined.add(group)
            consumer._presence_group = group
        except Exception as e:  # noqa: BLE001
            from djust._internal.exposure.diagnostics import log_failure

            log_failure(logger, e, "Error setting up presence group: %s", e, level="warning")

    async def _sync_push_scopes(self, view: Any) -> None:
        """Match the consumer's scoped-push groups to ``view.push_scope`` (#3004).

        See ``push.sync_push_scope_groups``: idempotent, joins new scopes and
        leaves dropped ones, logs (never raises) on a bad value or a layer
        error.
        """
        from djust.push import sync_push_scope_groups

        await sync_push_scope_groups(self._consumer, view)

    def on_handler_timing(self, view: Any, event_name: str, duration_ms: float) -> None:
        """Forward handler timing to the global percentile registry (#1907).

        Verbatim port of the WS bespoke view-path recording (websocket.py:3645):
        ``record_handler_timing(view_class, event_name, handler_ms)``. Best-effort —
        a telemetry failure must never disturb the event turn, so the import +
        record is wrapped (mirroring the bespoke ``try/except Exception: pass``)."""
        try:
            from djust.observability.timings import record_handler_timing

            record_handler_timing(view.__class__.__name__, event_name, duration_ms)
        except Exception:  # noqa: BLE001 — telemetry must never break the event turn
            pass

    def on_render_emitted(
        self,
        view: Any,
        *,
        reason: str,
        version: int,
        event_name: Optional[str],
        html: Optional[str] = None,
        patch_count: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit the DJE-053 warning + ``_emit_full_html_update`` signal (#1907).

        Verbatim fold of the WS bespoke render-branch observability the flip moves
        off ``_handle_event_inner``:

          * DJE-053 ``logger.warning`` for the ``version > 1`` no-patch fallback
            (websocket.py:4215-4237) — the production-visible developer diagnostic
            that MUST SURVIVE the flip (#1079). ``version <= 1`` (a genuine first
            render) logs at DEBUG instead, matching websocket.py:4239.
          * The ``_emit_full_html_update`` signal carrying ``reason`` +
            (for ``no_patches``) a context snapshot — the single source now that
            the bespoke call sites (websocket.py:4074/4091/4129/4254) are deleted.

        Best-effort: a telemetry/signal failure must never break the event turn."""
        from djust.websocket import _emit_full_html_update

        # The WS bespoke DJE-053 warning fires for EVERY no-patch html_update frame
        # whose Rust version is > 1 — including a deliberate ``_force_full_html``
        # (the bespoke ``force_full_html`` branch sets ``patches = None`` then falls
        # into the SAME no-patches ``else`` arm that logs DJE-053, websocket.py:4087
        # → 4215). Reproduce that exactly: the warning gate is "this frame carried no
        # patches AND the view had an established VDOM baseline", i.e. NOT a
        # first_render and NOT a patch-compression fallback (which had patches).
        _emits_dje053 = reason in ("no_patches", "force_full_html") and version > 1
        try:
            if _emits_dje053:
                template = getattr(view, "template_name", None) or "<inline template>"
                logger.warning(
                    "[djust] Event '%s' on %s fell back to full HTML update "
                    "(DJE-053). Template: %s. "
                    "VDOM diff returned no patches — this may "
                    "cause event listeners and DOM state to be lost. "
                    "Debugging steps: "
                    "(1) Verify your template has <div dj-root> wrapping "
                    "all dynamic content. "
                    "(2) If this event only updates client-side state, use "
                    "push_event + _skip_render = True instead. "
                    "(3) Run with DJUST_VDOM_TRACE=1 for detailed diff output. "
                    "(4) Run 'python manage.py check --tag djust' to detect "
                    "common configuration issues. "
                    "See: https://djust.org/errors/DJE-053",
                    sanitize_for_log(event_name or ""),
                    view.__class__.__name__,
                    sanitize_for_log(str(template)),
                )
            elif reason == "first_render":
                logger.debug("[WebSocket] First render, sending full HTML update.")
        except Exception:  # noqa: BLE001 — diagnostic logging must never break the turn
            logger.debug("DJE-053 diagnostic emit failed", exc_info=True)

        # Emit the transport-agnostic full-HTML-update signal. The signal subscriber
        # is dev tooling; a failure here must never disturb the event turn. The
        # ``html`` passed in is the rendered (pre-strip) full HTML so ``html_size`` +
        # ``html_snippet`` match the WS bespoke emit (websocket.py:4254-4269). The
        # ``no_patches`` context snapshot (#1908 item 2): the WS bespoke path captured
        # the ``get_context_data()`` dict it had in hand and passed it as
        # ``context_snapshot`` for the ``no_patches`` reason. ``_render_and_send`` now
        # threads that same dict in via ``context`` (only on the no-patch branch, only
        # when it had to call ``get_context_data()`` anyway — no extra render-cost),
        # so the runtime path carries the snapshot the bespoke path did. It is
        # DEBUG-tooling-only metadata (the signal's load-bearing fields are ``reason``
        # / ``version`` / ``event_name`` / ``html_size``); ``None`` everywhere else.
        # ``_previous_html`` is read-only (never assigned in production), so
        # ``previous_html_snippet`` is inert on both paths.
        try:
            from djust._internal.exposure.core import explicit_debug_projection

            html_for_snapshot = getattr(view, "_previous_html", None)
            context_snapshot = (
                explicit_debug_projection(view)
                if reason == "no_patches" and context is not None
                else None
            )
            _emit_full_html_update(
                view,
                reason,
                event_name,
                html,
                version,
                context_snapshot=context_snapshot,
                patch_count=patch_count,
                html_snippet=(html[:500] if reason == "no_patches" and html else None),
                previous_html_snippet=(
                    html_for_snapshot[:500]
                    if reason == "no_patches" and html_for_snapshot
                    else None
                ),
            )
        except Exception as exc:  # noqa: BLE001 — observability signal must never break the turn
            from djust._internal.exposure.diagnostics import log_failure

            # full_html_update uses send(), so application receivers'
            # exceptions arrive here.
            log_failure(
                logger, exc, "full-HTML-update signal emit failed", level="debug", traceback=True
            )

    def on_event_frame(
        self,
        view: Any,
        frame: Dict[str, Any],
        *,
        event_name: Optional[str],
        event_ref: Optional[int] = None,
    ) -> None:
        """Fold the DEBUG event-render residuals onto a runtime-emitted WS frame (#1908).

        Verbatim fold of the three residuals the bespoke ``_send_update`` owned (now
        deleted for the event path) that the runtime ``_render_and_send`` dropped:

          1. top-level ``timing`` / ``performance`` — gated on ``_should_expose_timing()``
             (DEBUG or ``DJUST_EXPOSE_TIMING``), exactly the bespoke gate
             (websocket.py:1407-1411); ``performance`` is the borrowed
             ``PerformanceTracker`` summary established by ``event_context``; and
          1b. the per-event ``_debug`` panel payload, via the consumer's existing
             ``_attach_debug_payload`` (its own DEBUG gate,
             websocket.py:1627); plus
          3. the cosmetic ``_current_event_name`` / ``_current_event_ref`` consumer
             attrs the bespoke handler set for its no-arg ``_dispatch_async_work()``.

        PRODUCTION byte-identical: ``_should_expose_timing()`` is False and
        ``_attach_debug_payload`` early-returns when ``DEBUG`` is False, so a prod
        frame is unchanged (both were absent in prod on the bespoke path too). The
        consumer event attrs are internal-only (never serialized).

        Best-effort: any failure here is swallowed — a debug decoration must never
        break the event turn.
        """
        consumer = self._consumer
        # (3) cosmetic parity: stamp the consumer event attrs the bespoke handler set.
        # Internal-only — never serialized onto the frame; read by the consumer's
        # ``_dispatch_async_work`` (not on the runtime event path, but kept for any
        # out-of-band consumer reader).
        try:
            consumer._current_event_name = event_name
            consumer._current_event_ref = event_ref
        except Exception:  # noqa: BLE001 — cosmetic attr stamp must never break the turn
            pass

        try:
            from djust.websocket import _should_expose_timing

            # (1) Performance summary from the borrowed tracker (event_context set it
            # current); mirrors the bespoke ``tracker.get_summary()`` feed.
            from djust.performance import PerformanceTracker

            tracker = PerformanceTracker.get_current()
            performance = tracker.get_summary() if tracker is not None else None

            # Top-level timing/performance — production-gated identically to the
            # bespoke ``_send_update`` (websocket.py:1402-1411). ``timing`` carries the
            # render duration the runtime stamped on the frame under ``_timing_render_ms``
            # (popped here so it never leaks onto the wire when the gate is closed).
            render_ms = frame.pop("_timing_render_ms", None)
            # ADR-032 D4: ``scope == "component"`` marks a scoped patch so the
            # debug panel and ``benchmark_event`` can tell it from a page render.
            scope = frame.pop("_timing_scope", None)
            if _should_expose_timing():
                if render_ms is not None:
                    frame["timing"] = {"render": render_ms}
                    if scope is not None:
                        frame["timing"]["scope"] = scope
                if performance:
                    frame["performance"] = performance

            # (1b) The per-event ``_debug`` panel payload (DEBUG + panel-active gated
            # inside the helper). Reuse the consumer's existing implementation so the
            # runtime path and the still-bespoke tick/broadcast/async paths share
            # ONE ``_debug`` shape (#1646). ``performance`` rides into ``_debug`` too,
            # matching the bespoke ``_attach_debug_payload(response, event_name, performance)``.
            attach = getattr(consumer, "_attach_debug_payload", None)
            if attach is not None:
                attach(frame, event_name, performance)
        except Exception:  # noqa: BLE001 — debug decoration must never break the event turn
            logger.debug("on_event_frame debug decoration failed", exc_info=True)

    @contextlib.asynccontextmanager
    async def event_context(self, view: Any) -> AsyncIterator[None]:
        """Borrow the consumer's render-lock + origin + observability for one event.

        ENTER mirrors the WS bespoke ``_handle_event_inner`` setup VERBATIM:

          * ``await consumer._render_lock.acquire()`` — the EXISTING consumer lock
            (websocket.py:3393), NOT a new one, so the runtime serializes against
            the WS-only ``_run_tick`` / ``server_push`` / ``db_notify`` render
            loops (the #560 version-interleave guard);
          * ``consumer._processing_user_event = True`` (websocket.py:3394) so ticks
            yield priority to user interactions;
          * set the #1677 origin-channel contextvar to the consumer's
            ``channel_name`` (websocket.py:3398-3400) so push_to_view broadcasts
            this handler emits skip this session's own redundant self-broadcast;
          * start a ``PerformanceTracker`` + the SQL ``capture_for_event`` scope
            (websocket.py:3150-3154 + 3469-3475) for observability.

        EXIT (``finally``) mirrors websocket.py:4311-4313: reset the origin token,
        clear ``_processing_user_event``, RELEASE the borrowed lock, then close the
        SQL-capture scope + restore the task-local tracker. Separate consumer
        tasks cannot overwrite each other's tracker; nested scopes restore the
        enclosing tracker even on exception or cancellation (#3089).
        """
        consumer = self._consumer

        # Acquire render lock to serialize with tick renders (#560). The lock is
        # the consumer's EXISTING object (websocket.py:3393) — borrowed, never
        # re-created — so it serializes against the WS tick/push/notify loops.
        await consumer._render_lock.acquire()
        consumer._processing_user_event = True

        # Tag any push_to_view broadcasts this handler emits with the originating
        # channel, so this same session skips its OWN redundant self-broadcast
        # (#1677). Reset in the finally below (websocket.py:3398-3400 / 4311).
        from djust import push as _djust_push

        _origin = getattr(consumer, "_origin_token", None)
        # Scoped to this turn: work the handler starts does not keep the tag
        # once the turn is over (the pushes it sends later are news here).
        _origin_turn = _djust_push.originating_turn(
            _origin() if callable(_origin) else getattr(consumer, "channel_name", None)
        )
        _origin_turn.__enter__()

        # Observability: comprehensive performance tracking (websocket.py:3150-3154)
        # + per-handler SQL-query capture (websocket.py:3469-3475). Both are
        # transport-owned scopes the runtime borrows so a runtime-routed WS event
        # populates the same debug/perf surfaces the bespoke path did.
        from djust.observability.sql import capture_for_event as _dj_sql_capture
        from djust.performance import PerformanceTracker

        tracker = PerformanceTracker()
        _tracker_token = PerformanceTracker.set_current(tracker)

        _sid = getattr(consumer, "session_id", None)
        # ``capture_for_event`` reads ``handler_name`` at enter, but the runtime
        # parses ``event_name`` INSIDE the wrapped body (after this CM has
        # entered), so it isn't available here. The session_id + event_id tags
        # are the load-bearing ones for query attribution; the per-event handler
        # name is omitted (the WS bespoke path tags it because its SQL scope wraps
        # only the handler call, where event_name is already known). See #1899.
        sql_scope = _dj_sql_capture(
            session_id=_sid,
            event_id=f"{_sid}:{time.perf_counter()}" if _sid else None,
            owner=view,  # ADR-038 D-d: params are redacted unless the owner allows details
        )
        sql_scope.__enter__()
        try:
            yield
            # A handler that called ``listen()`` joins its NOTIFY group now,
            # while the turn still holds the render lock (#2962).
            await self._join_listen_channels(view)
            # Likewise a handler that changed ``push_scope`` (#3004) -- unless
            # the view was replaced during the turn (a live_redirect does not
            # take the render lock): its scopes are not this socket's any more.
            if getattr(consumer, "view_instance", None) is view:
                await self._sync_push_scopes(view)
        finally:
            sql_scope.__exit__(None, None, None)
            PerformanceTracker.reset_current(_tracker_token)
            _origin_turn.__exit__(None, None, None)
            consumer._processing_user_event = False
            consumer._render_lock.release()

    async def explicit_event_request(self, view: Any) -> Any:
        """Supply freshly loaded session authentication for explicit events."""
        from djust._internal.exposure.auth import fresh_socket_request

        return await sync_to_async(fresh_socket_request)(view)

    # ------------------------------------------------------------------ #
    # Mount hooks (ADR-022 Iter 3 Phase 3.2, #1915)
    # WS implementations extracted from the former bespoke ``_mount_page``.
    # Wired into ``dispatch_mount`` in Phase 3.3a (#1917), and live for WS
    # mounts since Phase 3.3b (#1919).
    # ------------------------------------------------------------------ #

    def on_view_instantiated(self, view: Any) -> None:
        """Stamp WS consumer back-references on the freshly-instantiated view.

        Verbatim fold of the WS bespoke ``_mount_page`` post-instantiation
        stamps (#1915, Finding B):

          * ``view._ws_consumer = consumer`` (streaming support, and the
            ``flush_push_events()`` lookup that lets ``@background`` handlers
            flush push_commands mid-execution);
          * observability ``register_view(session_id, view)`` (weakref registry;
            never break the connection, websocket.py:2161-2167);
          * ``view._websocket_host`` / ``view._websocket_secure`` from the
            validated handshake scope (websocket.py:2268-2270) so
            runtime-rebuilt requests carry the same host (#1646).
        """
        consumer = self._consumer
        view._ws_consumer = consumer
        # A view mounted beside the page view knows its slot (#3252).
        slot_target = getattr(consumer, "target_id", None)
        if isinstance(slot_target, str) and slot_target:
            view._djust_slot_target = slot_target

        # Observability registry (weakrefs — best-effort; must never break the
        # connection, mirroring websocket.py:2161-2167).
        try:
            from djust.observability.registry import register_view

            register_view(consumer.session_id, view)
        except Exception as e:  # noqa: BLE001 — observability must never break a WS connection
            logger.warning("Failed to register view in observability registry: %s", e)

        # Validated handshake host/scheme stash (websocket.py:2243-2270). The
        # bespoke path computes this from ``validated_host_from_scope(scope)`` and
        # stamps it onto the view so runtime-rebuilt requests carry the same host
        # (#1646). Compute from the SAME validator + scope here. ``(None, False)``
        # for absent/invalid Hosts (non-browser clients) so the runtime falls back
        # to RequestFactory's default — matching the bespoke ``if host:`` guard.
        from djust.websocket import validated_host_from_scope

        scope = getattr(consumer, "scope", None) or {}
        host, is_secure = validated_host_from_scope(scope)
        view._websocket_host = host
        view._websocket_secure = is_secure

    def next_mount_version(self, html: Optional[str], rust_version: int = 1) -> int:
        """Stamp the consumer-owned NO-ARM wire version for the mount frame (#1915, Finding C).

        Returns ``consumer._next_version()`` — the SAME monotonic per-connection
        counter the bespoke ``_mount_page`` uses (websocket.py:2746). Crucially
        this is NOT ``_next_version_armed`` / ``_arm_recovery``: a mount
        ESTABLISHES the client VDOM baseline and has no prior frame to recover to,
        so ``_recovery_html`` MUST stay unset after a mount (distinct from
        :meth:`next_client_version`, which arms recovery for render-SEND frames).
        ``html`` and ``rust_version`` are accepted for signature parity with the
        Protocol but are unused on WS (the no-arm consumer counter is the source).
        """
        return int(self._consumer._next_version())

    async def on_mount_render_ready(self, view: Any, html: Optional[str]) -> Optional[str]:
        """Sticky preservation + ``sticky_hold`` frame before the mount frame (#1915, Finding B residual).

        Verbatim fold of the WS bespoke sticky block (websocket.py:2836-2903).
        On the ``live_redirect`` path the consumer staged a ``_sticky_preserved``
        dict; this keeps the survivors the template tag re-registered (it checks
        each child's expected class, inputs and request identity; bare slot
        markup never reattaches one), discards the rest, updates
        ``consumer._sticky_preserved`` to the authoritative survivor set, and emits the ``sticky_hold`` frame BEFORE the
        mount frame (ordering matters — the client's ``reattachStickyAfterMount``
        must see the hold first). The ``_sticky_auto_reattached`` set (reset per
        mount at websocket.py:2082) records survivors the template tag already
        re-registered, so we don't double-register them.

        It first joins the NOTIFY groups for channels ``listen()`` added in
        mount() or a session restore (#2962), and the presence group of the
        view's formatted ``presence_key`` (#3202): this is the first transport
        hook after mount() on every admitted mount.

        Returns ``html`` unchanged: sticky preservation adjusts child
        registration + emits a frame, it does not rewrite the mount HTML. No-op
        (returns ``html``) when no stickys were staged.
        """
        from djust._internal.transport.child_lifecycle import discard_sticky_child

        consumer = self._consumer
        # mount() (or a session restore) has run and the view is admitted:
        # join the NOTIFY groups for channels ``listen()`` added (#2962), and
        # the scoped-push groups for the view's ``push_scope`` (#3004).
        await self._join_listen_channels(view)
        await self._sync_push_scopes(view)
        await self._join_presence_group(view)
        sticky_preserved = getattr(consumer, "_sticky_preserved", None)
        if not sticky_preserved:
            return html

        try:
            survivors_final: Dict[str, Any] = {}
            auto_reattached: set[str] = getattr(consumer, "_sticky_auto_reattached", set())
            for sticky_id, child in list(sticky_preserved.items()):
                if sticky_id in auto_reattached:
                    # The tag already re-registered this survivor at render time;
                    # don't call _register_child again (it would ValueError), but
                    # keep it in survivors_final for an authoritative hold list.
                    survivors_final[sticky_id] = child
                else:
                    # No slot on the new page (or the tag did not reattach
                    # it): drop it, waiters included (#3244).
                    discard_sticky_child(child)
            consumer._sticky_preserved = survivors_final
            await consumer.send_json(
                {
                    "type": "sticky_hold",
                    "views": list(survivors_final.keys()),
                }
            )
        except Exception:  # noqa: BLE001 — defensive: never break mount
            logger.exception("failed to emit sticky_hold frame before mount")
        return html

    async def finalize_mount_auth(self, view: Any, verdict: Any) -> None:
        """Close the socket (4403) after a blocking mount-auth verdict (#1915, Finding E).

        The runtime path already SENT the verdict frame (error / navigate) and
        cleared ``view_instance``; this adds the transport-level
        ``close(code=4403)`` the WS bespoke ``_mount_page`` performed
        (websocket.py:2344-2399).

        ``verdict`` is a marker string describing the block kind. ALL verdicts
        gate the ``close(4403)`` on ``not consumer._mounting_in_batch`` (#291 /
        #1780, #1922): inside a ``mount_batch`` the socket is SHARED across
        sibling mounts, so closing it on ANY single view's blocking verdict —
        login redirect OR object/permission denial — collaterally drops the
        siblings (the #291 multiplexed-path failure). The denial still holds
        regardless: the runtime already sent the verdict frame (error /
        navigate) and cleared ``view_instance`` BEFORE this hook runs, so the
        blocked view is not mounted; only the socket-level close is suppressed
        in the batch case (the denied view simply reports in ``failed[]`` /
        ``navigate[]``, exactly as the redirect case already did).

          * ``"permission_denied"`` → close GATED on ``not mounting_in_batch``
            (#1922 — was unconditional, websocket.py:2345; over-closed the
            shared socket on a batched object/perm denial);
          * ``"redirect"`` / ``"hook_redirect"`` → close GATED on
            ``not consumer._mounting_in_batch`` (websocket.py:2368 / 2398) so a
            batched login-required view does NOT drop the shared socket's sibling
            mounts (#291 / #1780).

        A SINGLE (non-batch) blocking mount still closes 4403 for every verdict
        (``mounting_in_batch`` is ``False`` outside a batch).
        """
        consumer = self._consumer
        # The refused mount leaves the consumer with no mounted view, so it also
        # leaves every channel-layer group it holds. This matters inside a
        # mount_batch, where the socket stays open: the post-mount object-permission
        # refusal runs after ``on_view_mounted`` joined the view's groups.
        await self._leave_view_groups()
        # #1922 / #291: gate the close on the batch flag for ALL verdicts so a
        # single denied/redirected view inside a shared-socket mount_batch does
        # not kill the sibling mounts. The denial itself is already enforced
        # upstream (verdict frame sent + view_instance cleared).
        if not self.mounting_in_batch:
            await consumer.close(code=4403)

    async def send_view_refusal(self, reason: str, to: Optional[str] = None) -> bool:
        """Report a refused view beside the page view to its own container (#3252).

        True when this transport runs such a view (the ``view_refused`` frame is
        sent, addressed to it) and the caller sends nothing else; False for the
        page view, whose refusal is the page's: an error, or a navigation.
        """
        consumer = self._consumer
        if not (isinstance(getattr(consumer, "target_id", None), str) and consumer.target_id):
            return False
        await consumer.send_refusal(reason, to)
        return True

    @property
    def capture_document_title(self) -> bool:
        """True while the consumer mounts a ``live_redirect`` destination
        (#3036), so the runtime records the page's document ``<title>``."""
        return bool(getattr(self._consumer, "_live_redirect_mounting", False))

    @property
    def capture_page_shell(self) -> bool:
        """True while the consumer mounts a ``live_redirect`` destination
        (#3036), so the mount frame carries its page-shell fingerprint."""
        return bool(getattr(self._consumer, "_live_redirect_mounting", False))

    async def on_mount_failed(self, view: Any) -> None:
        """Undo what the mount set up for a view whose mount then failed.

        Stops the tick task ``on_view_mounted`` started (#3027), leaves the
        view / presence / db_notify groups it joined and untracks the presence
        ``mount()`` may have tracked: the view is not mounted, so nothing may
        still reach it or announce it."""
        await self._stop_tick_of(view)
        await self._leave_view_groups()
        if getattr(view, "_presence_tracked", False):
            from djust._internal.transport.child_lifecycle import untrack_view_presence

            await sync_to_async(untrack_view_presence)(view)

    async def _stop_tick_of(self, view: Any) -> None:
        """Only a task still ticking for THIS view is cancelled; a later mount
        on the socket owns its own task."""
        consumer = self._consumer
        task = getattr(consumer, "_tick_task", None)
        if task is None or task.done():
            return
        ticking_for = getattr(task, "_djust_tick_view", None)
        if ticking_for is not None and ticking_for is not view:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Expected: we just cancelled the tick task and only wait for it to
            # unwind.
            pass
        except Exception as exc:  # noqa: BLE001 — the loop logs its own errors
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                exc,
                "tick task ended with an error after a failed mount",
                level="debug",
                traceback=True,
            )
        if getattr(consumer, "_tick_task", None) is task:
            consumer._tick_task = None

    async def _leave_view_groups(self) -> None:
        """Leave the view / presence / db_notify groups the mount joined."""
        await leave_consumer_view_groups(self._consumer)

    @property
    def mounting_in_batch(self) -> bool:
        """Expose the consumer's ``_mounting_in_batch`` flag (#1915, #291)."""
        return bool(getattr(self._consumer, "_mounting_in_batch", False))


class SSESessionTransport:
    """Transport adapter wrapping ``SSESession``.

    Frames are pushed onto the session queue; the SSE stream generator
    drains them and writes ``data:`` lines to the client.
    """

    #: ``Turn.transport`` for turns this transport carries (ADR-044).
    turn_transport = "sse"
    #: The SSE session keeps the view between turns (``Transport.holds_view``):
    #: an event POST that reaches another process gets a 404, never a read
    #: of saved state.
    holds_view = True

    def __init__(self, session: Any):
        from djust._internal.transport.sse_channels import SSEChannelMember

        self._session = session
        #: This view's channel on the channel layer (#3885): what joins the
        #: ``push_to_view`` / push-scope / ``db_notify`` groups for it.
        self.channel_member = SSEChannelMember(self)

    @property
    def runtime(self) -> Any:
        """The runtime this transport carries (the page's, or a slot's)."""
        return self._session.runtime

    def turn_lock(self) -> Optional[asyncio.Lock]:
        """The SSE session's render lock, held by every turn and by a page
        replacement (``event_context``); a save-only flush takes it too."""
        return getattr(self._session, "_render_lock", None)

    @property
    def origin_token(self) -> Optional[str]:
        """What a push sent from one of this view's handlers is tagged with (#1677).

        The view's own channel: each SSE view has one, so only a view's push
        to its own class is skipped as its own echo."""
        return self.channel_member.channel_name

    def release_channel_member(self) -> None:
        """Stop receiving channel-layer messages and leave every group (#3885).

        Part of :meth:`ViewRuntime.stop_server_work`, the teardown every SSE
        close, navigation, slot release and failed mount runs."""
        self.channel_member.release()

    @property
    def turn_request(self) -> Any:
        """The page request this turn's view is (being) mounted under.

        The stream GET's, or the destination ``page_request`` a navigation or
        slot mount built from the live event POST -- so the principal is the
        POST's and the route the page's, never ``/djust/sse/<id>/message/``
        (#4255). The event POST itself is only a defensive fallback."""
        session = self._session
        return getattr(session, "_request", None) or getattr(session, "_event_request", None)

    @property
    def mount_turn_source(self) -> Optional[str]:
        """``"navigation"`` while a ``live_redirect_mount`` replaces the page view."""
        return "navigation" if getattr(self._session, "_replacing_view", False) else None

    @property
    def mount_is_reconnect(self) -> bool:
        """An EventSource reconnect re-opened the stream with a known session id."""
        return bool(getattr(self._session, "_mount_reconnect", False))

    @property
    def session_id(self) -> str:
        return str(self._session.session_id)

    @property
    def client_ip(self) -> Optional[str]:
        return getattr(self._session, "_client_ip", None)

    @property
    def _client_ip(self) -> Optional[str]:
        return self.client_ip

    @property
    def capture_page_shell(self) -> bool:
        """True while the session mounts a ``live_redirect_mount`` destination
        (#3036), so the mount frame carries its page-shell fingerprint."""
        return bool(getattr(self._session, "_replacing_view", False))

    async def send(self, data: Dict[str, Any]) -> None:
        # SSESession.push is a sync method (it uses queue.put_nowait).
        self._session.push(data)

    async def send_error(self, error: str, **kwargs: Any) -> None:
        await self._session.send_error(error, **kwargs)

    async def close(self, code: int = 1000) -> None:
        await self._session.close(code=code)

    def next_client_version(self, html: Optional[str], rust_version: int) -> int:
        """SSE has no per-connection consumer counter — preserve the Rust version (#1858).

        SSE stamps the raw ``render_with_diff()`` version on its frames today (see
        ``sse.py``); the #1788 consumer-counter unification never reached SSE, so SSE
        clients are calibrated to the Rust counter. Returning it unchanged keeps SSE
        behavior identical. (If SSE ever adopts a consumer-owned counter, this is the
        single place to wire it — tracked alongside #1858.)
        """
        return rust_version

    def build_request(self) -> Optional[Any]:
        """Return the REAL HTTP request that established the SSE stream.

        The stream-GET view stashes the request on the session
        (``session._request``) before driving ``dispatch_mount`` so the runtime
        mounts against the authenticated victim/owner request — preserving the
        legacy ``_sse_mount_view`` behavior (real ``request.user`` / session /
        path for auth + object-perm) after convergence (#1887, ADR-022 Iter 1).
        Returns ``None`` if no request was stashed (defensive — falls back to
        the runtime's synthesized request).
        """
        return getattr(self._session, "_request", None)

    async def on_view_mounted(self, view_instance: Any) -> None:
        """Stamp SSE-transport identity on the mounted view (legacy parity).

        ``_sse_mount_view`` set ``session.view_instance`` (the endpoint-level
        "is this session mounted?" reference the ``/message/``
        guards read, plus SSE introspection) and ``_sse_session_id`` /
        ``_sse_session`` on the view, and the real ``_websocket_query_string``
        from the request. The runtime already sets ``_websocket_session_id`` /
        ``_websocket_path``; this adds the SSE-only attrs so nothing the legacy
        path exposed is lost (#1887, ADR-022 Iter 1). Setting
        ``session.view_instance`` is load-bearing: the runtime owns
        ``runtime.view_instance`` for dispatch, but the SSE endpoints gate on
        ``session.view_instance`` — the two must agree after a successful mount.
        """
        session = self._session
        session.view_instance = view_instance
        view_instance._sse_session_id = session.session_id
        view_instance._sse_session = session
        request = getattr(session, "_request", None)
        if request is not None:
            view_instance._websocket_query_string = request.META.get("QUERY_STRING", "")
            # The stream built its request for the page (``page_request``);
            # unlike the mount frame's url, its path keeps a script prefix.
            view_instance._djust_page_path = request.path
        # The server-push view group and the class-level NOTIFY groups, joined
        # here as the WebSocket transport joins them (#3885): after the mount
        # was admitted, before mount().
        await self.channel_member.attach(view_instance)
        # The periodic tick, as the WebSocket starts it (#3809): the same
        # opt-in rule, run by this session's runtime.
        maybe_start_tick_task(session.runtime, type(view_instance))

    def client_backlogged(self) -> bool:
        """Whether the client has stopped reading server-driven frames (#3809).

        The session queue holds every frame until the stream writes it, and a
        producer never waits on it, so a stalled reader would grow it without
        bound. At ``_MAX_QUEUED_SERVER_FRAMES`` queued frames a tick is skipped
        and a push is deferred (see the runtime's back-pressure note)."""
        from djust import sse as _sse

        return bool(self._session.queue.qsize() >= _sse._MAX_QUEUED_SERVER_FRAMES)

    def render_busy(self, view: Any) -> bool:
        """Whether a turn holds the session's render lock right now (#3809).

        A server push that finds the session busy is deferred, as the
        WebSocket's is, instead of waiting inside the caller."""
        return bool(self._session._render_lock.locked())

    async def on_mount_failed(self, view: Any) -> None:
        """A view whose mount failed is not the session's mounted view.

        ``on_view_mounted`` set ``session.view_instance``, which the event and
        message endpoints read; clear it, stop the tick it started (#3809), and
        untrack the presence ``mount()`` may have tracked."""
        session = self._session
        session.runtime.stop_server_work(view)
        if getattr(session, "view_instance", None) is view:
            session.view_instance = None
        if getattr(view, "_presence_tracked", False):
            from djust._internal.transport.child_lifecycle import untrack_view_presence

            await sync_to_async(untrack_view_presence)(view)

    def on_handler_timing(self, view: Any, event_name: str, duration_ms: float) -> None:
        """No-op for SSE (#1907).

        The legacy SSE event path never recorded per-handler percentile timing —
        ``record_handler_timing`` was a WS-only telemetry call. Forwarding it here
        would be a behavior change for SSE (new telemetry rows), so it stays
        WS-scoped: SSE drops the timing exactly as it always has."""
        return None

    def on_render_emitted(
        self,
        view: Any,
        *,
        reason: str,
        version: int,
        event_name: Optional[str],
        html: Optional[str] = None,
        patch_count: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """No-op for SSE (#1907).

        SSE has no debug-panel ``full_html_update`` signal subscriber and the legacy
        SSE render path emitted neither the DJE-053 warning nor the signal, so this
        WS-scoped fold is a no-op on SSE — zero SSE behavior change. (The DJE-053
        warning is a developer diagnostic for the WS VDOM-baseline-loss case; SSE's
        own render path retains its existing logging.) ``context`` (#1908) is ignored
        — the SSE path never built a context snapshot."""
        return None

    def on_event_frame(
        self,
        view: Any,
        frame: Dict[str, Any],
        *,
        event_name: Optional[str],
        event_ref: Optional[int] = None,
    ) -> None:
        """No-op for SSE (#1908).

        The DEBUG event-render residuals (``_debug`` panel payload, top-level
        ``timing`` / ``performance``, the ``_current_event_*`` consumer attrs) are a
        WS debug-panel surface; the legacy SSE event path never carried them, so this
        fold is a no-op on SSE — zero SSE behavior change."""
        return None

    @contextlib.asynccontextmanager
    async def event_context(
        self, view: Any, lock_wait: Optional[float] = None
    ) -> AsyncIterator[None]:
        """Serialize event/results with SSE page replacement.

        With ``lock_wait`` the render lock is waited for at most that long, and
        ``asyncio.TimeoutError`` is raised before the turn runs (the bounded
        wait of a NOTIFY turn, #3885). At the end of a turn that completed,
        while it still holds the lock, the view's channel joins the NOTIFY
        groups of channels ``listen()`` added and follows a changed
        ``push_scope`` (#3885), as the WebSocket transport does after its
        turns (#2962, #3004)."""
        from djust.websocket import _acquire_render_lock

        lock = self._session._render_lock
        if lock_wait is None:
            await lock.acquire()
        else:
            await _acquire_render_lock(lock, lock_wait)
        try:
            yield
            if getattr(self._session, "view_instance", None) is view:
                await self.channel_member.sync(view)
        finally:
            lock.release()

    async def explicit_event_request(self, view: Any) -> Any:
        """Use the current owner-checked POST; never fall back to mount auth.

        A project without ``AuthenticationMiddleware`` gives the POST no user.
        The mount read its user from the session then, so the event does too.
        """
        request = getattr(self._session, "_event_request", None)
        self._session._event_request = None
        if request is not None:
            await sync_to_async(_derive_missing_principal)(request)
        return request

    # ------------------------------------------------------------------ #
    # Mount hooks (ADR-022 Iter 3 Phase 3.2, #1915; wired in Phase 3.3a, #1917)
    # SSE implementations: no-op / raw / refuse. SSE has no consumer to
    # back-reference, no sticky/live_redirect surface, and
    # no persistent socket to close — so these preserve SSE behaviour exactly.
    # ------------------------------------------------------------------ #

    def on_view_instantiated(self, view: Any) -> None:
        """Stamp the slot a view mounted beside the page view lives in (#3252).

        SSE has no WS consumer to back-reference; the SSE-transport identity
        stamp (``_sse_session_id`` / ``_sse_session`` / query string) already
        lands in :meth:`on_view_mounted`. The page view has no slot."""
        slot_target = getattr(self._session, "target_id", None)
        if isinstance(slot_target, str) and slot_target:
            view._djust_slot_target = slot_target

    async def send_view_refusal(self, reason: str, to: Optional[str] = None) -> bool:
        """Report a refused view beside the page view to its own container (#3252).

        See :meth:`WSConsumerTransport.send_view_refusal`."""
        session = self._session
        if not (isinstance(getattr(session, "target_id", None), str) and session.target_id):
            return False
        await session.send_refusal(reason, to)
        return True

    def next_mount_version(self, html: Optional[str], rust_version: int = 1) -> int:
        """SSE stamps the raw Rust ``render_with_diff()`` version on its mount frame.

        ADR-022 Iter 3 Phase 3.3a (#1917, Finding C). SSE has no consumer-owned
        counter (the #1788 unification never reached SSE — see
        :meth:`next_client_version`), so the mount frame keeps the raw Rust
        ``render_with_diff()`` version. Phase 3.3a wires ``dispatch_mount`` to
        route the mount version through this hook; SSE returns the ``rust_version``
        the runtime computed inline (the value it stamped before the wiring), so
        SSE clients stay calibrated to the Rust counter exactly as before. ``html``
        is unused (mirrors :meth:`next_client_version`, which returns its
        ``rust_version`` unchanged for the same reason).
        """
        return rust_version

    async def on_mount_render_ready(self, view: Any, html: Optional[str]) -> Optional[str]:
        """Join the groups mount() asked for; ``html`` is returned unchanged.

        mount() (or a session restore) has run and the view is admitted: its
        channel joins the NOTIFY groups of channels ``listen()`` added and the
        scoped-push groups of its ``push_scope`` (#3885), as the WebSocket
        transport does here (#2962, #3004). SSE has no sticky /
        ``live_redirect`` surface (#1915), so there is nothing else to do."""
        await self.channel_member.sync(view)
        return html

    async def finalize_mount_auth(self, view: Any, verdict: Any) -> None:
        """No-op for SSE (#1915, Finding E).

        SSE has no persistent socket to drop on a blocking mount-auth verdict —
        the verdict frame (error / navigate) the runtime already sent IS the
        SSE-side finalization. Nothing further to do."""
        return None

    @property
    def mounting_in_batch(self) -> bool:
        """SSE never mounts in a shared-socket batch (#1915, #291). Always ``False``."""
        return False


# ------------------------------------------------------------------ #
# ViewRuntime
# ------------------------------------------------------------------ #
