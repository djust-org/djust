"""Activity drain and embedded/sticky child routing for ViewRuntime (#4530)."""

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
from djust._internal.transport.adapters import (  # noqa: F401
    SSESessionTransport,
    Transport,
    WSConsumerTransport,
    _joins_presence_group,
)

if TYPE_CHECKING:
    from djust._internal.exposure.children import ChildStateSession
    from djust._internal.transport.async_batch import AsyncBatch


class _RuntimeChildrenMixin:
    """Activity drain and embedded/sticky child routing for ViewRuntime."""

    async def _flush_deferred_activity_events(self) -> None:
        """Drain the view's deferred-activity queues via the runtime re-dispatcher.

        Thin wrapper: hands the runtime itself to the ActivityMixin flush as the
        consumer-like dispatcher. No-op when the view has no ActivityMixin or no
        queued events. Best-effort — a drain bug must never break the event turn
        (mirrors the WS flush call-site guard, websocket.py:4290-4294)."""
        view = self.view_instance
        if view is None or not hasattr(view, "_flush_deferred_activity_events"):
            return
        from djust._internal.exposure.diagnostics import (
            diagnostic_scope,
            diagnostics_allowed,
            restrict_diagnostics,
        )

        try:
            # Owned embedded children too (#4179): snapshot first, so a child a
            # released handler disposes reaches the ownership check instead.
            children = _owned_descendants(view)
            await view._flush_deferred_activity_events(self)
            for child in children:
                if getattr(child, "_deferred_activity_events", None) and hasattr(
                    child, "_flush_deferred_activity_events"
                ):
                    await child._flush_deferred_activity_events(self)
        except Exception:  # noqa: BLE001 — never fail the event for a drain bug
            with diagnostic_scope():
                restrict_diagnostics(view)
                restrict_diagnostics(self.view_instance)
                if diagnostics_allowed():
                    logger.exception("dj_activity: runtime deferred-event flush raised")
                else:
                    logger.error("Protected deferred-event flush failed")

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
            self.turn_transport,
            source="deferred",
            view=target_view,
            event=event_name if isinstance(event_name, str) else None,
            params=MappingProxyType(params) if isinstance(params, dict) else None,
            scope=self.scope,
            session_id=self._turn_session_id(),
            port=self,
            ref=event_ref,
        )
        turn._locked = True  # the flush runs inside the event's event_context
        # #4322: the replay runs inside the CURRENT event's turn, whose ref its
        # error frames must not carry; its own ref was settled when it was
        # queued (the noop acknowledgement), so its errors carry none.
        with event_error_ref(None):
            await run_turn(
                turn,
                lambda _turn: self._dispatch_single_event_body(
                    target_view, event_name, params, event_ref
                ),
            )

    @_runtime_diagnostic_scope
    async def _dispatch_single_event_body(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Dispatch one released activity event, on every transport, without taking a lock.

        Re-runs validate → handler → render for ONE deferred ``(event_name, params)``
        pair WITHOUT acquiring a lock and WITHOUT re-entering ``event_context`` —
        the caller (``_flush_deferred_activity_events`` → the ActivityMixin flush)
        already runs inside ``event_context`` (which on WS holds the borrowed
        ``_render_lock``). On a socket, a server turn's drain comes here through
        the consumer, which authorizes each event first. Invariants:

        * The activity gate is NOT re-run — events reach this path only because
          the flush already decided they should dispatch (re-gating would re-queue
          them forever). ``params`` arrives with ``_activity`` stripped by the
          flush.
        * Still runs the FULL security pipeline (unsafe name, missing handler,
          decorator allowlist, per-handler rate limit, permission check), so a
          denied queued event is dropped exactly as a live one would be.
        * Exceptions are logged + swallowed so one bad queued event cannot break
          the rest of the drain (the flush also catches, defense-in-depth).
        """
        if target_view is not self.view_instance:
            # #4179: an event queued on an embedded child's activity.
            await self._dispatch_released_child_event(target_view, event_name, params, event_ref)
            return
        from djust.websocket import _compute_changed_keys, _resolve_skip_render, _snapshot_assigns

        from djust._internal.exposure.diagnostics import diagnostics_allowed, restrict_diagnostics

        restrict_diagnostics(target_view)

        # --- security / validation (shared with the live path) -------------
        handler = await _validate_event_security(
            self.transport,
            event_name,
            target_view,
            self._rate_limiter,
            root_view=self.view_instance,
        )
        if handler is None:
            return

        positional_args = (params or {}).pop("_args", []) if isinstance(params, dict) else []
        coerce = get_handler_coerce_setting(handler)
        validation = validate_handler_params(
            handler,
            params or {},
            event_name,
            coerce=coerce,
            positional_args=positional_args,
        )
        if not validation["valid"]:
            logger.warning(
                "Runtime deferred-activity event %r failed param validation: %s",
                sanitize_for_log(event_name or ""),
                sanitize_for_log(validation["error"]),
            )
            return
        coerced_params = validation.get("coerced_params", params)
        call_args, call_kwargs = validated_call_arguments(validation)

        # --- handler invocation -------------------------------------------
        from djust._handler_cache import cached

        handler = cached(target_view, handler, call_args, call_kwargs)
        pre_assigns = _snapshot_assigns(self.view_instance)
        _handler_start = time.perf_counter()
        try:
            await _call_handler(handler, call_kwargs or None, positional_args=call_args)
            restrict_diagnostics(target_view)
        except Exception:  # noqa: BLE001 — never break the flush
            restrict_diagnostics(target_view)
            _abandon_failed_turn(target_view, _handler_start)
            from djust._internal.exposure.diagnostics import server_exception_detail_enabled

            # The server log may name the failure under the #4180 opt-in.
            if diagnostics_allowed() or server_exception_detail_enabled():
                logger.exception(
                    "Runtime deferred-activity event %r on %s raised during dispatch",
                    sanitize_for_log(event_name or ""),
                    type(target_view).__name__,
                )
            else:
                logger.error("Protected deferred event failed")
            return

        # Waiter notification (ADR-002) — same posture as the live path.
        self._notify_waiters_safely(
            target_view,
            event_name,
            coerced_params or {},
            log_message="Waiter notification for deferred %r failed: %s",
            log_args=(event_name or "",),
        )

        # --- render + emit one frame (mirrors the live skip/render split) --
        # Bind the mounted view to a non-None local for the direct-attribute
        # writes below (caller guarantees a mounted view on this re-dispatch path;
        # the guard narrows Optional[Any] and is behavior-equivalent).
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            return
        # Deferred events have the same commit-before-ack contract as live
        # events, including handlers that explicitly request no render (#3253).
        snapshot_fields: Dict[str, Any] = {}
        if not await self.commit_explicit_turn(view, source="event", children=False):
            return
        snapshot_fields = await self._explicit_event_snapshot(view)

        # _resolve_skip_render owns the skip decision (#2834/#2847) — the same
        # resolution as dispatch_event / server_push / db_notify / tick. The
        # helper consumes ``_skip_render`` whenever set (a stale True never
        # leaks) and lets ``_force_full_html`` win.
        skip_render = _resolve_skip_render(view)
        force_html = getattr(view, "_force_full_html", False)
        if not skip_render and not force_html:
            post_assigns = _snapshot_assigns(view)
            if pre_assigns == post_assigns and not rows_written(view):
                skip_render = True
            else:
                view._changed_keys = _compute_changed_keys(pre_assigns, post_assigns)

        from djust._internal.transport.async_batch import AsyncBatch

        async_batch = AsyncBatch(view)
        has_async = bool(async_batch.token)

        if skip_render:
            if not await self._persist_explicit_children_after_event(view):
                return
            # (_skip_render was already consumed by _resolve_skip_render —
            # it is the single owner of that reset, #2834/#2847.)
            noop_msg: Dict[str, Any] = {
                "source": "event",
                "event_name": event_name,
            }
            if event_ref is not None:
                noop_msg["ref"] = event_ref
            if has_async:
                noop_msg["async_pending"] = True
            _take_form_reset(view, noop_msg)
            noop_msg.update(async_batch.fields())
            noop_msg.update(snapshot_fields)
            await self._send_render(noop_msg)
            self._dispatch_async_work(event_name, async_batch)
            return

        await self._render_and_send(
            event_name=event_name,
            has_async=has_async,
            async_batch=async_batch,
            force_html=force_html,
            event_ref=event_ref,
            scoped_component=_scoped_component_for(view, getattr(view, "_changed_keys", None)),
            snapshot_fields=snapshot_fields,
        )
        self._dispatch_async_work(event_name, async_batch)

    def _notify_waiters_safely(
        self,
        view: Any,
        event_name: str,
        params: Dict[str, Any],
        *,
        log_message: str,
        log_args: Tuple[Any, ...],
    ) -> None:
        """Notify once, preserving owner restrictions and legacy warning text."""
        from djust._internal.exposure.diagnostics import (
            diagnostic_scope,
            diagnostics_allowed,
            restrict_diagnostics,
            watch_diagnostic_owner,
        )

        with diagnostic_scope():
            watch_diagnostic_owner(self, "view_instance")
            restrict_diagnostics(view)
            if not hasattr(view, "_notify_waiters"):
                return
            try:
                view._notify_waiters(event_name, params)
            except Exception as exc:  # noqa: BLE001 — waiter bugs must not break events
                restrict_diagnostics(view)
                restrict_diagnostics(self.view_instance)
                if diagnostics_allowed():
                    logger.warning(
                        log_message,
                        *(sanitize_for_log(str(arg)) for arg in log_args),
                        exc,
                    )
                else:
                    logger.warning("Protected waiter notification failed")

    # ------------------------------------------------------------------ #
    # Embedded-child routing (ADR-022 Iter 2 Phase 2.1)
    #
    # Two transport-agnostic child-routing subsystems, ported from the WS
    # ``_handle_event_inner`` (websocket.py) verbatim for the security-critical
    # bits. WS keeps its own copy until Phase 2.3; these are the runtime ADDs.
    # ------------------------------------------------------------------ #

    async def _dispatch_sticky_child_event(
        self,
        data: Dict[str, Any],
        event_name: str,
        params: Dict[str, Any],
        positional_args: List[Any],
        event_ref: Optional[int],
    ) -> bool:
        """Route a ``view_id``-targeted event to a sticky/embedded child view.

        Mirrors the WS ``_handle_event_inner`` sticky-child block
        (websocket.py:3176-3198 + the embedded framing at ~4010-4019):

        * resolve the child via ``view_instance._get_all_child_views()``,
        * validate the handler against the CHILD (``target_view``), call it,
        * notify the child's waiters (ADR-002), render the child's template via
          the single-sourced :func:`~djust.websocket.render_embedded_child_html`,
        * emit a scoped ``embedded_update {view_id, html, event_name}`` frame.

        Security: the client-supplied ``view_id`` is NEVER echoed into the
        user-facing error string — only logged sanitized via
        ``sanitize_for_log(view_id)`` in the structured ``extra`` (verbatim from
        the WS path, websocket.py:3191-3197).

        Returns ``True`` if the event was routed to a child (caller returns),
        ``False`` to fall through to the single-view path (the SSE no-op case:
        no ``view_id``, or no child registry, or the id is the top-level view).
        """
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            return False
        view_id = params.pop("view_id", None)
        if not view_id or view_id == getattr(view, "_view_id", None):
            # No child routing requested (or the id IS the top-level view):
            # fall through to the single-view path.
            return False

        all_children = view._get_all_child_views() if hasattr(view, "_get_all_child_views") else {}
        target_view = all_children.get(view_id)
        if target_view is None:
            target_view = _explicit_descendant(view, view_id)
        if target_view is None:
            # Security: don't echo a client-supplied view_id into the
            # user-facing error string. The id is already logged via the
            # structured event for callers that need to trace it.
            await self.transport.send_error(
                "Embedded view not found",
                extra={"view_id": sanitize_for_log(view_id)},
            )
            return True

        # #4179: an event for a hidden (not eager) activity inside the child is
        # queued on the child, as a root event is on the root, and released by
        # the drains with the child's own checks. The marker never reaches
        # handler validation.
        activity = params.pop("_activity", None)
        if (
            activity
            and hasattr(target_view, "is_activity_visible")
            and not target_view.is_activity_visible(activity)
            and not target_view._is_activity_eager(activity)
        ):
            target_view._queue_deferred_activity_event(activity, event_name, params, event_ref)
            noop: Dict[str, Any] = {"source": "event", "event_name": event_name}
            if event_ref is not None:
                noop["ref"] = event_ref
            await self._send_render(noop, self.view_instance, target_view)
            return True

        await self._run_child_event(
            target_view, view_id, event_name, params, positional_args, event_ref
        )
        return True

    async def _dispatch_released_child_event(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int],
    ) -> None:
        """Run a released activity event queued on an embedded child (#4179).

        The child path of a live child event: explicit checks, handler, object
        permission, the child's own render and ``embedded_update``. A child no
        longer on the page is dropped without an error frame.
        """
        root = self.view_instance
        if root is None or not _still_owned(root, target_view):
            logger.debug(
                "Released activity event for an embedded view no longer on the page dropped"
            )
            return
        params = dict(params or {})
        positional_args = params.pop("_args", [])
        await self._run_child_event(
            target_view, target_view._view_id, event_name, params, positional_args, event_ref
        )

    async def _run_child_event(
        self,
        target_view: Any,
        view_id: str,
        event_name: str,
        params: Dict[str, Any],
        positional_args: List[Any],
        event_ref: Optional[int],
    ) -> None:
        """Authorize, run, render and answer one event on an embedded child."""
        view = self.view_instance
        from djust._internal.exposure.core import ExposureError

        event_request = getattr(view, "_djust_event_request", None)

        def resolve_explicit_child() -> ChildStateSession | None:
            from djust._internal.exposure.children import child_event_adapter
            from djust._internal.exposure.sessions import request_binding
            from djust.auth.core import check_view_auth

            if (
                event_request is None
                or request_binding(event_request) != self._explicit_mount_binding
            ):
                raise ExposureError("Missing current child event authorization")
            adapter = child_event_adapter(target_view, view, event_request, require_delivered=True)
            target_view.request = event_request
            if check_view_auth(target_view, event_request, event=True) is not None:
                raise ExposureError("Child event authorization denied")
            return adapter

        try:
            await sync_to_async(resolve_explicit_child)()
        except Exception:  # noqa: BLE001 — fail closed without provider values
            await self.transport.send_error(
                "Child event authorization failed. Please reload the page.",
                code="permission_denied",
            )
            return

        # Validate the handler against the CHILD (not the parent) — mirrors WS
        # using ``target_view`` for handler lookup (websocket.py:3498).
        handler = await _validate_event_security(
            self.transport,
            event_name,
            target_view,
            self._rate_limiter,
            root_view=self.view_instance,
        )
        if handler is None:
            return

        coerce = get_handler_coerce_setting(handler)
        validation = validate_handler_params(
            handler, params, event_name, coerce=coerce, positional_args=positional_args
        )
        if not validation["valid"]:
            logger.error(
                "Runtime: parameter validation failed (embedded child): %s",
                sanitize_for_log(validation["error"]),
            )
            await self.transport.send_error(
                validation["error"],
                validation_details={
                    "expected_params": validation["expected"],
                    "provided_params": validation["provided"],
                    "missing_params": validation.get("missing", []),
                    "type_errors": validation["type_errors"],
                },
            )
            return

        coerced_params = validation.get("coerced_params", params)
        call_args, call_kwargs = validated_call_arguments(validation)
        from djust._handler_cache import cached

        handler = cached(target_view, handler, call_args, call_kwargs)

        _handler_start = time.perf_counter()
        try:
            await _call_handler(handler, call_kwargs or None, positional_args=call_args)
        except Exception:  # noqa: BLE001 — no handler values in client errors
            _abandon_failed_turn(target_view, _handler_start)
            await self.transport.send_error("Child event failed.", code="event_error")
            return

        # Waiter notification (ADR-002 Phase 1b) — resolve waiters on the CHILD
        # view. Best-effort: a waiter bug must never break the event.
        self._notify_waiters_safely(
            target_view,
            event_name,
            coerced_params or {},
            log_message="Waiter notification for embedded child %r failed: %s",
            log_args=(event_name,),
        )

        # A child's declared state is saved with the page (below).
        try:
            from djust.auth.core import enforce_object_permission

            await sync_to_async(resolve_explicit_child)()
            await sync_to_async(enforce_object_permission)(target_view, event_request)
            # The shared post-render batch saves the owner and reconciles
            # nested slots together; no separate pre-render child flush.
        except Exception:  # noqa: BLE001 — no success frame on failure
            await self.transport.send_error(
                "Child state unavailable. Please reload the page.", code="state_error"
            )
            return

        # Render just the child's subtree (single-sourced render core) and emit
        # the scoped full-HTML ``embedded_update`` frame. Mirrors the WS
        # ``_render_embedded_child`` + ``_emit_full_html_update("embedded_child")``
        # + the ``embedded_update`` send (websocket.py:3905-3920 / 4010-4018).
        from djust.websocket import _emit_full_html_update, render_embedded_child_html

        try:
            html = await sync_to_async(render_embedded_child_html)(target_view)
        except Exception:
            await self.transport.send_error("Child rendering unavailable.", code="render_error")
            return
        if not await self._persist_explicit_children_after_event(view):
            return
        _emit_full_html_update(target_view, "embedded_child", event_name, html, 0)

        msg: Dict[str, Any] = {
            "view_id": view_id,
            "html": html,
            "event_name": event_name,
        }
        if event_ref is not None:
            msg["ref"] = event_ref
        from djust._internal.transport.async_batch import AsyncBatch

        child_batch = AsyncBatch(target_view)
        msg.update(child_batch.fields())
        # Root effects first, then the child's (its side effects carry their
        # own audio scope), in the one frame.
        await self._send_render_frame(msg, self.view_instance, target_view)
        await self._flush_all_pending("event", self.view_instance, target_view)
        # Dispatch any background work the child handler scheduled (WS parity).
        from djust._internal.transport.child_async import dispatch_child_work

        assert child_batch is not None
        dispatch_child_work(self, target_view, event_name, child_batch)
        # Work the handler queued on another explicit child (a sibling or
        # descendant) runs under that child's owner too, not at its next
        # event (ADR-038 E3-3, decided 2026-09-22).
        self._dispatch_explicit_child_queues(event_name)
        # A child handler that showed its own hidden activity releases that
        # activity's queue in the same round trip, as a root handler does (#4179).
        await self._flush_deferred_activity_events()

    async def _dispatch_component_event(
        self,
        event_name: str,
        params: Dict[str, Any],
        positional_args: List[Any],
        event_ref: Optional[int],
    ) -> bool:
        """Route a ``component_id``-targeted event to a child LiveComponent.

        Mirrors the WS ``_handle_event_inner`` component block
        (websocket.py:3336/3354-3479 + the ``component_event`` framing at
        ~4024-4032). Per #1467 canon, ``component_id`` routing does NOT reassign
        ``target_view`` — the handler runs on the COMPONENT but waiters and the
        emitted frame are scoped to the PARENT view (LiveComponents have no
        separate VDOM/waiter buffer in Phase 1).

        Key invariants carried verbatim from WS:

        * the handler is validated against the COMPONENT, not the parent;
        * ``_notify_waiters`` is called on the PARENT view with ``component_id``
          injected into the kwargs so predicates can disambiguate which
          component fired (websocket.py:3468-3469);
        * the parent re-renders to full HTML (``component_event`` frame) because
          component VDOM is separate from the parent's.

        Returns ``True`` if a ``component_id`` was present (handled here),
        ``False`` to fall through (the SSE no-op case + every plain event).
        """
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            return False
        from djust.websocket_utils import _safe_error, component_id_refusal

        refused = component_id_refusal(params)
        if refused is not None:
            # Before the lookup: an unhashable id raised from it (#4134).
            logger.warning("Runtime: %s", sanitize_for_log(refused))
            await self.transport.send_error(_safe_error(refused, "Event rejected"))
            return True
        component_id = params.get("component_id")
        if not component_id:
            return False

        # The lookup every transport shares (#4046, ``_component_state``): an
        # explicit view's interactive component only by its tagged wire id;
        # an ADR-031 descriptor nothing has materialised yet falls through to
        # the view-level alias that `__set_name__` wired (it resolves the
        # instance from `component_id` itself), as the HTTP fallback does.
        from djust._internal.state.component_state import (
            PASS_THROUGH,
            STALE,
            resolve_component_target,
        )

        component = resolve_component_target(view, component_id)
        if component is PASS_THROUGH:
            return False
        if component is None or component is STALE:
            # A stale id (its row removed) is refused here like an unknown one:
            # this connection's page was re-rendered when the row went.
            # Verbatim WS shape (websocket.py:3358-3362).
            error_msg = f"Component not found: {component_id}"
            logger.error("Runtime: %s", sanitize_for_log(error_msg))
            await self.transport.send_error(error_msg)
            return True

        # Validate the handler against the COMPONENT (websocket.py:3380-3382).
        handler = await _validate_event_security(
            self.transport, event_name, component, self._rate_limiter, root_view=view
        )
        if handler is None:
            return True

        # Strip component_id from the params passed to the handler (the handler
        # signature never expects it). Mirrors websocket.py:3388-3389.
        event_data = dict(params)
        event_data.pop("component_id", None)

        coerce = get_handler_coerce_setting(handler)
        validation = validate_handler_params(
            handler, event_data, event_name, coerce=coerce, positional_args=positional_args
        )
        if not validation["valid"]:
            logger.error(
                "Runtime: parameter validation failed (component): %s",
                sanitize_for_log(validation["error"]),
            )
            await self.transport.send_error(
                validation["error"],
                validation_details={
                    "expected_params": validation["expected"],
                    "provided_params": validation["provided"],
                    "missing_params": validation.get("missing", []),
                    "type_errors": validation["type_errors"],
                },
            )
            return True

        coerced_event_data = validation.get("coerced_params", event_data)
        call_args, call_kwargs = validated_call_arguments(validation)

        # ADR-032: a bound component's event may patch only its own subtree
        # when the handler changed nothing else — decided from the snapshot,
        # not from the template alone (decision driver 2).
        from djust.components.base import BoundComponent
        from djust.websocket import _compute_changed_keys, _snapshot_assigns

        from djust._internal.state.component_subscriptions import ComponentDeclaration
        from djust.components._interactive import EventRefused

        pre_assigns = (
            _snapshot_assigns(view)
            if isinstance(component, (BoundComponent, ComponentDeclaration))
            else None
        )
        _handler_start = time.perf_counter()
        try:
            await _call_handler(handler, call_kwargs or None, positional_args=call_args)
        except EventRefused as refusal:
            # The component refused the event's input before changing
            # anything (#4046): a refused event, as on the HTTP fallback.
            # The refusal's text goes to the server log only (the project's
            # logging rule), never to the client: every view answers the
            # generic message, with no DEBUG traceback (it carries the text).
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                refusal,
                "Runtime: event %s refused by %s: %s",
                sanitize_for_log(event_name),
                type(component).__name__,
                sanitize_for_log(str(refusal)),
                level="warning",
            )
            await self.transport.send_error("Event rejected", _exc_info=(None, None, None))
            return True
        except Exception as exc:
            response = handle_exception(
                exc,
                error_type="event",
                event_name=event_name,
                view_class=view.__class__.__name__,
                logger=logger,
                log_message=(
                    f"Error in {view.__class__.__name__}."
                    f"{sanitize_for_log(event_name)}() (component event)"
                ),
            )
            _abandon_failed_turn(view, _handler_start)
            await self.transport.send(response)
            return True

        # Propagate the component event to the PARENT view's waiters with the
        # component_id injected (ADR-002 Phase 1b/1c, websocket.py:3456-3479).
        # Before the save, as the view route notifies before it commits: a
        # failed or deferred save must not hide the event from its waiters.
        notify_kwargs = dict(coerced_event_data or {})
        # The component's own id: for an explicit view's interactive component
        # the wire id carries a per-session tag (#4046), the id does not.
        notify_kwargs.setdefault("component_id", component.component_id)
        self._notify_waiters_safely(
            view,
            event_name,
            notify_kwargs,
            log_message="Waiter notification for component event %r on %s failed: %s",
            log_args=(event_name, component_id),
        )

        # Component events return before the ordinary view event commit below,
        # so commit here. An explicit view commits (E3) on EVERY component
        # event: a declaration's output handler, or a component's
        # ``send_parent``, can write the view's declared fields (#3211).
        #
        # After the commit, every component frame carries the refreshed signed
        # client snapshot, as the view route's frames do: the commit moved the
        # ``persist="server"`` fields to this turn, and a reconnect with the
        # client's older token would restore them next to ``persist="client"``
        # fields from an earlier turn (#3231).
        snapshot_fields: Dict[str, Any] = {}
        if view is self.view_instance:
            if not await self.commit_explicit_turn(view, source="event"):
                return True
            snapshot_fields = await self._explicit_event_snapshot(view)

        from djust._internal.transport.async_batch import AsyncBatch

        async_batch = AsyncBatch(view)

        # A handler that set ``self._view._skip_render`` asked for no render
        # this turn. ``_resolve_skip_render`` is the single owner of that flag
        # on every route (#2834): it consumes it, and ``_force_full_html`` still
        # wins. Without it here the flag rendered anyway and then leaked into
        # the next view event, which answered ``noop`` (#2924).
        from djust.websocket import _resolve_skip_render

        if _resolve_skip_render(view):
            await self._send_component_noop(event_name, event_ref, async_batch, snapshot_fields)
            return True

        # ADR-032 D5: the scoped path first. Same helper as the runtime event
        # path; the frame is the ``patch`` frame that path emits.
        changed = None
        if pre_assigns is not None and not getattr(view, "_force_full_html", False):
            changed = _compute_changed_keys(pre_assigns, _snapshot_assigns(view))
            # A click whose handler changed nothing (close on a closed sheet,
            # a second "accept", a push-only handler) is a ``noop``, as the
            # view route answers — not a page render shipped as a 30 KB
            # ``html_update`` (#2922). ``_flush_all_pending`` below drains any
            # push events before the noop goes out, as on the view route.
            if not changed and not rows_written(view):
                await self._send_component_noop(event_name, event_ref, async_batch, snapshot_fields)
                return True

        if changed and _scoped_component_for(view, changed) is component:
            _scoped_start = time.perf_counter()
            scoped = await self._render_scoped_component(view, component)
            if scoped is not None:
                await self._send_scoped_patch_frame(
                    view,
                    scoped,
                    (time.perf_counter() - _scoped_start) * 1000,
                    event_name=event_name,
                    event_ref=event_ref,
                    async_batch=async_batch,
                    snapshot_fields=snapshot_fields,
                )
                await self._flush_all_pending("event")
                self._dispatch_async_work(event_name, async_batch)
                return True

        # Component VDOM is separate from the parent's, so re-render the parent
        # to full HTML and emit a ``component_event`` frame (websocket.py:4024-4032).
        from djust.websocket import _emit_full_html_update

        try:
            html, _patches, version = await sync_to_async(view.render_with_diff)()
        finally:
            _drop_processor_replay(view)
        # The forced full HTML this render honoured is consumed here, as
        # ``_render_and_send`` consumes it on the view route; left set, every
        # later component_id event would bypass the noop and scoped branches
        # until a view-route turn reset it (#2923 review).
        if getattr(view, "_force_full_html", False):
            view._force_full_html = False
        if html and hasattr(view, "_strip_comments_and_whitespace"):
            html = view._strip_comments_and_whitespace(html)
        if html and hasattr(view, "_extract_liveview_content"):
            html = view._extract_liveview_content(html)
        _emit_full_html_update(view, "component_event", event_name, html, version)

        wire_version = self.transport.next_client_version(html, version)
        msg: Dict[str, Any] = {
            "html": html,
            "version": wire_version,
            "event_name": event_name,
            "source": "event",
        }
        if event_ref is not None:
            msg["ref"] = event_ref
        msg.update(async_batch.fields())
        msg.update(snapshot_fields)
        await self._send_render_frame(msg)
        # Effects that could not ride a frame (a refused contract manifest).
        await self._flush_all_pending("event")

        # Dispatch any background work the component handler scheduled (WS parity).
        self._dispatch_async_work(event_name, async_batch)
        return True

    async def _send_component_noop(
        self,
        event_name: str,
        event_ref: Optional[int],
        async_batch: "AsyncBatch",
        snapshot_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        """End a ``component_id`` turn that renders nothing: drain the queued
        side effects, answer ``noop`` (advertising the captured background
        batch) and start that batch — the view route's skip shape (#2922,
        #2924). An explicit view's noop carries the refreshed client snapshot,
        and its queued side effects follow it, as on the view route (#3231)."""
        noop_msg: Dict[str, Any] = {
            "source": "event",
            "event_name": event_name,
        }
        if event_ref is not None:
            noop_msg["ref"] = event_ref
        _take_form_reset(self.view_instance, noop_msg)
        noop_msg.update(async_batch.fields())
        if snapshot_fields:
            # Stored at receipt, before the effects apply (see the view route).
            noop_msg.update(snapshot_fields)
        await self._send_render(noop_msg)
        self._dispatch_async_work(event_name, async_batch)
        await self._flush_deferred_activity_events()

    # ------------------------------------------------------------------ #
    # URL-change dispatch (shared between WS and SSE in this PR)
    # ------------------------------------------------------------------ #
