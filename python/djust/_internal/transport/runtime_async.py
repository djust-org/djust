"""Background task execution and SSE server-originated turns for ViewRuntime (#4530)."""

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
from djust._internal.transport.adapters import (  # noqa: F401
    SSESessionTransport,
    Transport,
    WSConsumerTransport,
    _joins_presence_group,
)

if TYPE_CHECKING:
    from djust._internal.transport.async_batch import AsyncBatch
    from djust._internal.transport.server_turn import ServerWork


class _RuntimeAsyncMixin:
    """Background task execution and SSE server-originated turns for ViewRuntime."""

    # ------------------------------------------------------------------ #
    # Background work (start_async / @background) — runtime parity (#1887).
    #
    # The legacy SSE event path dispatched ``start_async`` callbacks via
    # ``_sse_run_async_work`` after the event render/noop. The runtime's
    # ``dispatch_event`` set the ``async_pending`` wire flag but had no
    # dispatcher, so converging SSE onto it without this would silently
    # break ``start_async`` / ``@background`` for SSE consumers (a #1646
    # gap inside the convergence target). These mirror the legacy SSE
    # helpers (``sse.py:_sse_run_async_work`` / ``_sse_execute_async_task``)
    # and the WS ``_dispatch_async_work`` / ``_run_async_work`` shape, but
    # push through ``self.transport.send`` so they are wire-blind.
    #
    # Reached via ``dispatch_event`` for BOTH transports now: SSE since Iter 1,
    # and WS since #1907 THE FLIP ("event" joined ``RUNTIME_OWNED_VERBS``).
    # A WS event's ``start_async`` / ``@background`` work therefore dispatches
    # through THIS runtime helper (which pushes via ``self.transport.send`` →
    # ``consumer.send_json``, wire-blind) rather than the consumer's own
    # ``_dispatch_async_work``. The consumer helper is still reached by the
    # WS-only non-event paths (ticks / server_push / db_notify / the bespoke
    # deferred-activity re-dispatcher). The two are behaviorally equivalent for
    # the event turn (both flush start_async + @background callbacks off-thread).
    # ------------------------------------------------------------------ #

    def _dispatch_explicit_child_queues(self, event_name: Optional[str]) -> None:
        """Run explicit child work queued at mount or by a parent turn (E3-3).

        A routed child event drains its own child's queue. Work a child queued
        in ``mount()`` (during the parent's render) or that a parent handler
        queued on a child is otherwise stranded until that child's next routed
        event. Each owner gets its own batch and the owned, re-authorized
        completion path of :func:`djust._child_async.dispatch_child_work`; no
        parent acknowledgement advertises or completes it.
        """
        root = self.view_instance
        if (
            root is None
            or self._explicit_mount_binding is None
            or getattr(root, "_djust_child_disposed", False)
        ):
            return
        # Imported past the early return: this runs after every turn,
        # on the event loop (#3095).
        from djust._internal.transport.async_batch import AsyncBatch
        from djust._internal.transport.child_async import dispatch_child_work

        pending = [root]
        seen: set = set()
        owners = []
        while pending and len(seen) < 257:
            parent = pending.pop()
            if id(parent) in seen:
                continue
            seen.add(id(parent))
            registry = getattr(parent, "_child_views", None)
            if type(registry) is not dict:
                continue
            for slot, child in tuple(registry.items()):
                if (
                    getattr(child, "_parent_view", None) is not parent
                    or getattr(child, "_view_id", None) != slot
                    or getattr(child, "_djust_child_disposed", False)
                ):
                    continue
                owners.append(child)
                pending.append(child)
        for child in owners:
            if not getattr(child, "_async_tasks", None):
                continue
            batch = AsyncBatch(child)
            if batch.token:
                dispatch_child_work(self, child, event_name, batch)

    def _dispatch_async_work(
        self, event_name: Optional[str], batch: Optional["AsyncBatch"] = None
    ) -> None:
        """Schedule any ``start_async`` callbacks queued during the handler.

        Drains the named-task dict (``_async_tasks``), matching
        ``LiveViewConsumer._dispatch_async_work``. Fire-and-forget: each task
        runs in its own ``ensure_future`` so the event POST returns promptly
        and results stream in via the transport when ready.

        Event callers pass the batch already advertised by their acknowledgement.
        Unmigrated lifecycle callers retain their existing queue-drain behavior.
        """
        view = self.view_instance
        if batch is not None:
            if view is not batch.owner:
                batch.discard(self.transport)
                return

            async def run_captured(name: str, callback: Any, args: Any, kwargs: Any) -> None:
                if self.view_instance is not batch.owner:
                    return
                await self._execute_async_task(name, callback, args, kwargs, event_name)

            batch.dispatch(self.transport, run_captured)
            self._dispatch_explicit_child_queues(event_name)
            return
        if not view:
            return
        self._dispatch_explicit_child_queues(event_name)

        from djust.mixins.async_work import spawn_async_task

        tasks = getattr(view, "_async_tasks", None)
        if tasks:
            for task_name, (callback, args, kwargs) in list(tasks.items()):
                spawn_async_task(
                    view,
                    task_name,
                    callback,
                    self._execute_async_task(task_name, callback, args, kwargs, event_name),
                )
            view._async_tasks = {}

    async def _execute_async_task(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str],
    ) -> None:
        """Run one background task as an ``async``/``start`` turn (ADR-044).

        The turn chain runs before the callback starts (context a middleware
        sets reaches the callback); its result is handled in a nested
        ``async``/``result`` turn. See :meth:`_execute_async_task_body`.
        """
        # The task outlives the turn that queued it; on SSE that turn's request
        # executors die with the POST (#3097, #3200 review B-b). Before the
        # chain, so middleware runs with the task's own executors.
        _detach_from_finished_request()
        view = self.view_instance
        if not view:
            return
        await run_turn(
            Turn(
                "async",
                self.turn_transport,
                source="start",
                view=view,
                event=task_name if isinstance(task_name, str) else None,
                scope=self.scope,
                session_id=self._turn_session_id(),
                port=self,
            ),
            lambda _turn: self._execute_async_task_body(
                task_name, callback, args, kwargs, event_name
            ),
        )

    async def _run_async_start_turn(
        self, view: Any, task_name: Any, start: Callable[[], Awaitable[None]]
    ) -> None:
        """Run background work (a child's task) as an ``async``/``start`` turn."""
        await run_turn(
            Turn(
                "async",
                self.turn_transport,
                source="start",
                view=view,
                event=task_name if isinstance(task_name, str) else None,
                scope=self.scope,
                session_id=self._turn_session_id(),
                port=self,
            ),
            lambda _turn: start(),
        )

    async def _run_async_result_turn(
        self,
        view: Any,
        task_name: Any,
        complete: Callable[[], Awaitable[None]],
        source: str = "result",
    ) -> None:
        """Handle a background result as an ``async``/``result`` turn (ADR-044).

        Called with the transport's render lock held (inside ``event_context``).
        """
        turn = Turn(
            "async",
            self.turn_transport,
            source=source,
            view=view,
            event=task_name if isinstance(task_name, str) else None,
            scope=self.scope,
            session_id=self._turn_session_id(),
            port=self,
        )
        turn._locked = True
        await run_turn(turn, lambda _turn: complete())

    async def _execute_async_task_body(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str],
    ) -> None:
        """Run one background task and stream the re-rendered result.

        Hands the mounted view's task to :meth:`_execute_explicit_async_task`,
        which starts the callback only under fresh authority, routes any
        callback failure through ``handle_async_result`` so the client is never
        left stuck in a loading state, commits declared state and emits the
        result frame (ADR-038 E3, D-k/D-l).
        """
        # ``_detach_from_finished_request`` already ran (in the turn wrapper).
        view = self.view_instance
        if not view:
            return
        await self._execute_explicit_async_task(view, task_name, callback, args, kwargs, event_name)

    async def _settle_cancelled_async(self, view: Any, event_name: Optional[str]) -> None:
        """End the loading state a cancelled task's event announced.

        The runtime twin of ``LiveViewConsumer._settle_cancelled_async``
        (#2963): the event's reply carried ``async_pending``, so the client
        keeps the event's loading state until a ``source="async"`` frame
        naming the event arrives. A cancelled task skips its result handler,
        so render the view's current state as that frame instead (#2969).
        Work no event owns (``event_name`` None) announced nothing.
        """
        if event_name is None:
            return
        try:
            async with self.transport.event_context(view):
                if self.view_instance is not view:
                    return
                # Never skipped (#4123): this frame is what ends the loading state.
                await self._render_async_result(event_name)
        except Exception:  # noqa: BLE001 — a settle frame must never raise out of a task
            logger.warning("Explicit cancelled background settle failed")

    async def _execute_explicit_async_task(
        self,
        view: Any,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str],
    ) -> None:
        """Run the root's background task under fresh authority.

        Here (ADR-038 E3, D-k/D-l) the callback starts only after a fresh
        authorization, the result is handled only after another one, declared
        server state is committed before the result frame, and a revoked or
        failed turn is dropped with a static error. Nothing here logs or sends
        exception values; application result handlers still get their own
        exception object.
        """
        from djust._internal.transport.surviving_work import is_surviving
        from djust.mixins.async_work import consume_async_cancel, run_async_callback

        # cancel_async() / cancel_async_all() before the task started (#2969).
        # No settle frame on this path: an event turn's batch ends the client's
        # loading state with its ``async_complete`` token, and unbatched
        # (server-originated) work carries ``event_name=None``, so no loading
        # state was announced.
        if consume_async_cancel(view, task_name):
            return
        # The root twin of ``_child_async._check_owner`` (#4211): a teardown
        # (disconnect, owner replacement, disposal) advances the work
        # generation. Work cancelled by it keeps nothing: no session write,
        # no view state, no frame.
        generation = getattr(view, "_async_work_generation", 0)

        def released() -> bool:
            return (
                self.view_instance is not view
                or bool(getattr(view, "_djust_child_disposed", False))
                or getattr(view, "_async_work_generation", 0) != generation
            )

        async with self._explicit_event_lock, self.transport.event_context(view):
            try:
                await self.authorize_explicit_turn(view)
            except Exception:  # noqa: BLE001 — no auth provider values on the wire/log
                if is_surviving(callback):
                    # Decision 4 (#4182): a disposed view cannot be re-authorized.
                    logger.warning(
                        "survive_disconnect task %s did not start: its view could not be "
                        "re-authorized",
                        sanitize_for_log(task_name),
                    )
                if self.view_instance is view:
                    await self.deny_explicit_turn()
                return
            finally:
                view.__dict__.pop("_djust_event_request", None)
        # The request the callback runs with: what it writes to its session is
        # committed with the result, under the result's own authorization (#4162).
        callback_request = view.request

        result = error = None
        try:
            result = await run_async_callback(callback, args, kwargs, owner=view)
        except Exception as exc:  # noqa: BLE001 — only the owning application sees it
            from djust._internal.exposure.diagnostics import log_failure_for

            error = exc
            log_failure_for(
                logger,
                (view,),
                exc,
                "Runtime: error in start_async callback '%s' on %s",
                task_name,
                type(view).__name__,
                level="warning",
                traceback=True,
            )

        if released():
            logger.debug("Explicit background result discarded after teardown or owner replacement")
            return
        # Cancelled while running: skip the result handler and render (#2969).
        if consume_async_cancel(view, task_name):
            return

        async with self._explicit_event_lock, self.transport.event_context(view):

            async def complete() -> None:
                try:
                    try:
                        await self.authorize_explicit_turn(view)
                    except Exception:  # noqa: BLE001
                        if self.view_instance is view:
                            await self.deny_explicit_turn()
                        return
                    if released():
                        # Torn down while the result was authorized: nothing
                        # is carried, handled, saved or sent (#4211).
                        return
                    from djust._internal.state.session_merge import carry_session_writes

                    carry_session_writes(
                        getattr(callback_request, "session", None),
                        getattr(view.request, "session", None),
                    )

                    async def keep_session_writes() -> None:
                        # A failure renders and saves nothing of the view, but
                        # what the work wrote to the session before it is kept,
                        # with or without ``handle_async_result``: the work's
                        # other effects stand too, and the fallback, which runs
                        # the work inside its request, keeps them (#4162).
                        try:
                            await sync_to_async(_save_session_writes_unless)(view, released)
                        except Exception as exc:  # noqa: BLE001 — storage errors carry values
                            from djust._internal.exposure.diagnostics import log_failure_for

                            log_failure_for(
                                logger,
                                (view,),
                                exc,
                                "Runtime: session writes of task '%s' not stored: %s",
                                task_name,
                                exc,
                                level="warning",
                                traceback=True,
                            )

                    handler = getattr(view, "handle_async_result", None)
                    if callable(handler):
                        try:
                            await call_async_result(
                                view, handler, task_name, result=result, error=error
                            )
                        except Exception as exc:  # noqa: BLE001
                            from djust._internal.exposure.diagnostics import log_failure_for

                            log_failure_for(
                                logger,
                                (view,),
                                exc,
                                "Runtime: error in handle_async_result for task '%s'",
                                task_name,
                                level="warning",
                                traceback=True,
                            )
                            await keep_session_writes()
                            return
                    elif error is not None:
                        # Legacy parity: an unhandled failure renders nothing.
                        await keep_session_writes()
                        return
                    if released():
                        return
                    from djust._internal.state.automatic_state import turn_serial

                    serial_before = turn_serial(view)
                    if not await self.commit_explicit_turn(
                        view, source="async", async_result=True, released=released
                    ):
                        return
                    snapshot_fields = await self._explicit_event_snapshot(view)
                    # A result that changed nothing renders and sends nothing
                    # (#4123); the batch's ``async_complete`` ends the
                    # client's loading state (#4309).
                    await self._render_async_result(
                        event_name,
                        snapshot_fields=snapshot_fields,
                        skip_unchanged=snapshot_delivers_nothing(snapshot_fields, serial_before),
                    )
                finally:
                    view.__dict__.pop("_djust_event_request", None)

            await self._run_async_result_turn(view, task_name, complete)

    async def _render_async_result(
        self,
        event_name: Optional[str],
        snapshot_fields: Optional[Dict[str, Any]] = None,
        *,
        force_html: bool = False,
        source: str = "async",
        broadcast: bool = False,
        skip_unchanged: bool = False,
    ) -> None:
        """Re-sync + re-render after background work and emit the result frame.

        ``skip_unchanged`` (async results, #4123): when the sync reports that
        nothing changed since the last render, render nothing and send no
        frame; the turn's pending work is still flushed. The caller passes it
        only when the frame's snapshot fields tell the page nothing new
        (``snapshot_delivers_nothing``). A forced render always renders.

        Shared by the success + error paths of ``_execute_async_task``. Stamps
        the transport's client-checked wire version (#1858) and drains the
        turn-end queues so push_events / deferred / etc. scheduled inside the
        background callback reach the client.

        The result frame carries ``source="async"`` (ADR-022 Iter 2 Phase 2.3a)
        so it matches the WS ``_run_async_work`` frames (websocket.py:1166/1186/
        1223/1238), which all tag ``source="async"``. Without this, the runtime's
        async-result frames were the lone untagged twin of the WS ones — a #1646
        parallel-path drift INSIDE the convergence target. The client uses
        ``source`` to distinguish an out-of-band background-completion update from
        the in-turn ``source="event"`` response, so the tag must agree across
        transports. Goes LIVE for SSE + ``url_change`` async work (both use the
        runtime async dispatcher today); WS picks it up post-flip (Phase 2.3b).
        """
        view = self.view_instance
        if not view:
            return
        # The turn committed its declared state before it got here.
        if skip_unchanged and not force_html:
            if not await sync_to_async(sync_reports_render_needed)(view):
                await self._flush_all_pending(source)
                return
        elif hasattr(view, "_sync_state_to_rust") and not _shared_render.wants(view):
            await sync_to_async(view._sync_state_to_rust)()
        if _shared_render.wants(view):
            html, patches, version = await sync_to_async(_shared_render.render_shared)(view)
        else:
            html, patches, version = await sync_to_async(view.render_with_diff)()
        wire_version = self.transport.next_client_version(html, version)
        from djust.mixins.rust_bridge import full_html_requested

        if force_html or full_html_requested(view):
            # An explicit catch-up turn (#3200) or a full-page request: a
            # patch against the browser's DOM is not safe / not wanted.
            patches = None
        # Consume any render request once, as the WebSocket twins do
        # (_background_render.py, websocket.py): set_changed_keys()'s
        # RENDER_REQUESTED keeps the diff, but must not leak to later ticks
        # or events (#4286).
        if getattr(view, "_force_full_html", False):
            view._force_full_html = False

        if patches is not None:
            patch_list = fast_json_loads(patches) if isinstance(patches, str) else patches
            msg: Dict[str, Any] = {
                "patches": patch_list,
                "version": wire_version,
                "event_name": event_name,
                "source": source,
            }
        else:
            if hasattr(view, "_strip_comments_and_whitespace"):
                html = view._strip_comments_and_whitespace(html)
            if hasattr(view, "_extract_liveview_content"):
                html = view._extract_liveview_content(html)
            msg = {
                "html": html,
                "version": wire_version,
                "event_name": event_name,
                "source": source,
            }
        if broadcast:
            # A server push (#3809) is tagged as the WebSocket's push turn tags
            # its frames, so the client treats both transports alike.
            msg["broadcast"] = True
        if snapshot_fields:
            # An explicit root's refreshed signed snapshot (ADR-038 E3).
            msg.update(snapshot_fields)
        await self._send_render_frame(msg)
        await self._flush_all_pending(source)

    # ------------------------------------------------------------------ #
    # Server-originated turns over SSE (#3809).
    #
    # The turn itself is the WebSocket's: ``_server_turn.run_server_turn``. What
    # is here is what differs. A socket's consumer owns its lock, its queue of
    # deferred pushes and its worker-pool hop; an SSE session borrows its render
    # lock through ``transport.event_context`` (the #560 version-interleave
    # guard; a runtime-local lock would not serialize against the event spine).
    # ``push_to_view`` groups, push scopes and ``db_notify`` arrive through the
    # channel layer: each SSE view's ``SSEChannelMember`` (``_sse_channels``)
    # joins the same groups as the WebSocket consumer and hands each message to
    # :meth:`server_push` / :meth:`db_notify` below (#3885).
    #
    # Back-pressure. A WebSocket tick or push awaits ``send`` under the render
    # lock, so a client that does not read slows them. An SSE frame is a
    # ``put_nowait`` on the session queue, so nothing slows a producer. While
    # the queue holds ``_MAX_QUEUED_SERVER_FRAMES`` frames or more (the client
    # is not draining), a tick is skipped and a push is deferred (queued,
    # coalescing, bounded: the newest wins), exactly as when a turn is in
    # progress. Frames answering an event are never held back.
    # ------------------------------------------------------------------ #

    async def server_push(self, view: Any, event: Dict[str, Any]) -> bool:
        """Run ``event`` (``{"handler": ..., "payload": ...}``) on ``view`` as a
        ``push``/``server_push`` turn, deferring it while the session is busy.

        The SSE twin of ``LiveViewConsumer._server_push_to_view``: a push that
        finds a turn in progress, a client that is not draining, or earlier
        pushes still queued, is queued and replayed in arrival order once the
        render lock frees; identical queued pushes coalesce and the queue is
        bounded, as on the socket (#3001). A failing handler or render is
        logged and swallowed, as on the socket. A push for a view whose mount
        was admitted but whose mount frame is not out yet (mount() is running)
        is queued and replayed once the frame is sent, as the socket delivers
        it after the mount; if that mount then fails or is refused, the queued
        push is discarded with the view (``stop_server_work``) (#3885).
        Returns whether the push was run or queued; ``False`` when ``view`` is
        not the mounted view (replaced, closed, or not admitted).
        """
        if view is None or self.view_instance is not view:
            return False
        _shared_render.arrived(event)
        if self._mount_sent_for is not view:
            if self._admitted_mount_view is not view:
                return False
            logger.debug("[djust] server_push on %s deferred — mounting", type(view).__name__)
            self._defer_server_push(view, event, start_drain=False)
            return True
        task = self._push_drain_task
        draining = task is not None and not task.done()
        # ``draining`` also covers earlier pushes still queued (the queue is only
        # non-empty while a drain runs), so a push never overtakes them.
        if draining or self._server_turn_busy(view) or self._client_backlogged():
            logger.debug("[djust] server_push on %s deferred — session busy", type(view).__name__)
            self._defer_server_push(view, event)
            return True
        await self._run_server_push(view, lambda: [event])
        return True

    def _server_turn_busy(self, view: Any) -> bool:
        """Whether a turn holds the lock(s) a server-originated turn would take."""
        if self._explicit_event_lock.locked():
            return True
        busy = getattr(self.transport, "render_busy", None)
        return bool(busy and busy(view))

    def _client_backlogged(self) -> bool:
        """Whether the client has stopped draining server-driven frames."""
        backlogged = getattr(self.transport, "client_backlogged", None)
        return bool(backlogged and backlogged())

    def _defer_server_push(
        self, view: Any, event: Dict[str, Any], *, start_drain: bool = True
    ) -> None:
        """Queue a push that found the session busy and make sure a drain runs.

        ``LiveViewConsumer._defer_server_push``'s rules: an identical push
        already waiting is superseded (it keeps the position of its latest
        arrival), the queue is bounded and drops the OLDEST past the bound, and
        each entry remembers the view it was addressed to, so a push queued
        before a navigation or a close is dropped rather than applied to
        another view.
        """
        queue = self._deferred_pushes
        if queue is None:
            from djust.websocket import _MAX_DEFERRED_PUSHES

            queue = self._deferred_pushes = collections.deque(maxlen=_MAX_DEFERRED_PUSHES)
        for queued in list(queue):
            if queued[0] is view and queued[1] == event:
                queue.remove(queued)
                _shared_render.superseded(event)
        if len(queue) == queue.maxlen:
            logger.debug("[djust] deferred server_push queue full — dropping the oldest")
        queue.append((view, event))
        if start_drain:
            self._start_push_drain()

    def _start_push_drain(self) -> None:
        """Make sure a drain of the deferred pushes is running."""
        task = self._push_drain_task
        if task is None or task.done():
            self._push_drain_task = asyncio.ensure_future(self._drain_deferred_pushes())

    async def _drain_deferred_pushes(self) -> None:
        """Replay the deferred pushes, in order, as turns on the lock they waited for."""
        queue = self._deferred_pushes
        while queue:
            view = self.view_instance
            if view is None:
                queue.clear()
                return
            if self._client_backlogged():
                # The client is not reading: hold the pushes (they coalesce and
                # are bounded) until it does, or until the view goes away.
                await asyncio.sleep(_BACKLOG_POLL_S)
                continue

            def take(view: Any = view, queue: Any = queue) -> List[Dict[str, Any]]:
                # After the lock: pushes that queued while this waited join the
                # same turn, so a backlog costs one render (#3001). Entries for
                # a view that has since been replaced are dropped.
                events: List[Dict[str, Any]] = []
                while queue:
                    queued_view, event = queue.popleft()
                    if queued_view is view:
                        events.append(event)
                return events

            await self._run_server_push(view, take)

    async def db_notify(self, view: Any, message: Dict[str, Any]) -> bool:
        """Run ``view.handle_info(message)`` for a PostgreSQL NOTIFY as a
        ``push``/``db_notify`` turn, and render. The SSE twin of
        ``LiveViewConsumer._db_notify_to_view`` (#3885).

        Best-effort, as on the WebSocket (#813): it waits for the turn locks at
        most ``websocket._SERVER_TURN_LOCK_WAIT_S`` (the bound the socket's
        push, tick and NOTIFY turns use), then is dropped, not queued. A NOTIFY
        is also dropped while the client is not reading. Returns whether the
        turn ran.
        """
        from djust import websocket as _ws

        if view is None or self.view_instance is not view or self._mount_sent_for is not view:
            return False
        if self._client_backlogged():
            logger.debug("[djust] db_notify on %s skipped — client backlogged", type(view).__name__)
            return False
        ran = await self._run_server_push(
            view,
            lambda: [message],
            source="db_notify",
            lock_wait=_ws._SERVER_TURN_LOCK_WAIT_S,
        )
        if not ran:
            logger.debug("[djust] db_notify on %s skipped — render lock held", type(view).__name__)
        return ran

    @contextlib.asynccontextmanager
    async def _server_turn_locks(
        self, view: Any, lock_wait: Optional[float]
    ) -> AsyncIterator[None]:
        """The explicit-exposure turn lock, then the
        transport's render lock (``event_context``). With ``lock_wait``, each is
        waited for at most that long; one still held then raises
        :class:`_TurnLockBusy` before the body runs."""
        from djust.websocket import _acquire_render_lock

        explicit = self._explicit_event_lock
        if lock_wait is None:
            await explicit.acquire()
        else:
            try:
                await _acquire_render_lock(explicit, lock_wait)
            except asyncio.TimeoutError:
                raise _TurnLockBusy() from None
        try:
            if lock_wait is None:
                context = self.transport.event_context(view)
            else:
                # A bounded wait is SSE-only (``SSESessionTransport.event_context``):
                # the WebSocket's NOTIFY turn runs in its consumer.
                bounded: Any = self.transport
                context = bounded.event_context(view, lock_wait=lock_wait)
            async with contextlib.AsyncExitStack() as stack:
                try:
                    await stack.enter_async_context(context)
                except asyncio.TimeoutError:
                    # The render lock was still held after ``lock_wait``: the
                    # turn did not start. A timeout from the turn's own body
                    # (below) is not this, and propagates unchanged.
                    raise _TurnLockBusy() from None
                yield
        finally:
            explicit.release()

    async def _run_server_push(
        self,
        view: Any,
        take: Callable[[], List[Dict[str, Any]]],
        source: str = "server_push",
        lock_wait: Optional[float] = None,
    ) -> bool:
        """Take the render lock, then run what ``take()`` returns as one push turn.

        Never raises: a failure is logged and the caller (a view's task, or the
        drain with a batch already popped) carries on, as the socket's push turn
        does. Work the handlers queued with ``start_async`` runs once the lock is
        free (#2955), even when the render failed. Returns ``False`` only when
        ``lock_wait`` ran out before the locks were free (nothing ran).
        """
        from djust._internal.transport.server_turn import NotifyWork, PushWork

        work: Optional[ServerWork] = None
        try:
            async with self._server_turn_locks(view, lock_wait):
                events = take()
                if events and self.view_instance is view:
                    if source == "db_notify":
                        work = NotifyWork(events[0])
                    else:
                        work = PushWork(events)
                    turn = Turn(
                        "push",
                        self.turn_transport,
                        source=source,
                        view=view,
                        scope=self.scope,
                        session_id=self._turn_session_id(),
                        port=self,
                    )
                    turn._locked = True

                    async def body(_turn: Turn) -> None:
                        # NOTIFY messages are the application's: nothing is
                        # added to those.
                        _shared_render.expect(view, [dict(event) for event in events])
                        try:
                            await self._locked_server_turn(view, work)
                        finally:
                            _shared_render.settle(view)

                    await run_turn(turn, body)
        except _TurnLockBusy:
            return False
        except Exception as exc:  # noqa: BLE001 — logged, never into the caller
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                exc,
                "Error in server_push: %s",
                type(exc).__name__,
                level="warning",
                traceback=True,
            )
        if work is not None and work.ran and self.view_instance is view:
            self._dispatch_async_work(None)
        return True

    async def _locked_server_turn(self, view: Any, work: "ServerWork") -> bool:
        """Run a server-originated turn under the locks the caller holds, with
        the view's tenant bound: :func:`djust._server_turn.run_server_turn`,
        as on the socket. Whether a frame was sent."""
        from djust._internal.transport.server_turn import run_server_turn

        try:
            with _tenant_context(getattr(view, "_tenant", None)):
                return await run_server_turn(self, view, work)
        finally:
            view.__dict__.pop("_djust_event_request", None)

    # What ``run_server_turn`` asks of a runtime (``_server_turn.ServerTurnPort``).

    async def _start_server_turn(self, view: Any, work: "ServerWork") -> bool:
        try:
            await self.authorize_explicit_turn(view)
        except Exception:  # noqa: BLE001 — no auth provider values on the wire/log
            if self.view_instance is view:
                await self.deny_explicit_turn()
            return False
        await work.run(self, view)
        return True

    async def _sync_server_turn_groups(self, view: Any) -> None:
        """Nothing: ``SSESessionTransport.event_context`` does it as each turn ends."""

    async def _send_server_turn(self, view: Any, work: "ServerWork") -> bool:
        if not await self.commit_explicit_turn(view, source="async"):
            return False
        snapshot_fields = await self._explicit_event_snapshot(view)
        frame = {"event_name": None, **work.frame}
        await self._render_async_result(snapshot_fields=snapshot_fields, **frame)
        return True

    async def _release_activity_events(self, view: Any) -> None:
        await self._flush_deferred_activity_events()

    async def _run_tick(self, interval: float) -> None:
        """The SSE twin of ``LiveViewConsumer._run_tick``: one :meth:`_tick_once`
        every ``interval`` seconds until the view goes away or the task is cancelled."""
        own_view = self.view_instance
        while True:
            await asyncio.sleep(interval)
            view = self.view_instance
            if view is None or (own_view is not None and view is not own_view):
                # Closed, navigated away, or another view mounted (it has its own task).
                return
            try:
                await self._tick_once(view)
            except Exception as exc:  # noqa: BLE001 — a failing tick must not end the loop
                from djust._internal.exposure.diagnostics import log_failure_for

                log_failure_for(
                    logger,
                    (view,),
                    exc,
                    "Error in tick handler: %s",
                    type(exc).__name__,
                    level="warning",
                    traceback=True,
                )

    async def _tick_once(self, view: Any) -> bool:
        """One tick: ``handle_tick``, render when state changed, send. Returns
        whether a frame was sent. The SSE twin of ``LiveViewConsumer._tick_once``.

        Every early return is a skip, not a stop. A tick yields to a turn in
        progress and to a client that is not draining (it is skipped, not
        queued: the next interval picks up any change, #560), waits for the
        mount frame, and runs the turn chain, so
        ``DJUST_CONFIG["sync_turn_wrapper"]`` and ``LIVEVIEW_MIDDLEWARE`` apply.
        """
        if self.view_instance is not view or self._mount_sent_for is not view:
            return False  # gone, or still mounting: the client has nothing to patch yet
        if self._server_turn_busy(view) or self._client_backlogged():
            logger.debug("[djust] Tick on %s skipped — session busy", type(view).__name__)
            return False
        from djust._internal.transport.server_turn import TickWork

        sent = False
        work = TickWork()
        explicit_lock = self._explicit_event_lock
        try:
            async with explicit_lock, self.transport.event_context(view):
                if self.view_instance is not view:
                    return False
                turn = Turn(
                    "push",
                    self.turn_transport,
                    source="tick",
                    view=view,
                    scope=self.scope,
                    session_id=self._turn_session_id(),
                    port=self,
                )
                turn._locked = True

                async def body(_turn: Turn) -> None:
                    nonlocal sent
                    sent = await self._locked_server_turn(view, work)

                await run_turn(turn, body)
        finally:
            # start_async work handle_tick queued runs once the lock is free
            # (#2955), even when the render failed.
            if work.ran and self.view_instance is view:
                self._dispatch_async_work(None)
        return sent

    def stop_server_work(self, view: Any = None) -> None:
        """Stop the tick and drop the queued pushes of ``view`` (every one when
        ``None``), and release the transport's channel-layer membership (#3885). Safe from any thread: ``SSESession.shutdown`` also runs on a
        worker thread (``_StreamGuard.abandon``), where ``Task.cancel`` on the
        loop's task is not allowed, so off the loop the work is handed to it.

        A drain already waiting on the lock finds an empty queue (or another
        view) and ends by itself; nothing it holds outlives the lock.
        """

        def stop() -> None:
            if view is None or self._state_dirty_view is view:
                # Its flush timer goes too; the caller flushed what it had to.
                self._forget_state_flush()
            task = self._tick_task
            if task is not None:
                ticking_for = getattr(task, "_djust_tick_view", None)
                if view is None or ticking_for is None or ticking_for is view:
                    self._tick_task = None
                    if not task.done():
                        # A task of a CLOSED loop (multi-loop teardown) cannot be
                        # woken: ``cancel`` raises, and nothing is left to cancel.
                        with contextlib.suppress(RuntimeError):
                            task.cancel()
            queue = self._deferred_pushes
            if queue:
                if view is None:
                    queue.clear()
                else:
                    for queued in [q for q in queue if q[0] is view]:
                        queue.remove(queued)

        # The view's channel-layer membership goes with it (#3885). Thread-safe
        # on its own (it hands the work to its loop), so it runs here, not in
        # ``stop`` which may be deferred to a loop that is not running.
        release = getattr(self.transport, "release_channel_member", None)
        if release is not None:
            release()

        owner = self._tick_task or self._push_drain_task
        loop = owner.get_loop() if owner is not None else None
        try:
            here: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if loop is None or loop is here or loop.is_closed() or not loop.is_running():
            stop()
        else:
            loop.call_soon_threadsafe(stop)
