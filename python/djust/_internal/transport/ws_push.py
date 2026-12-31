"""Server push, presence, db_notify, ticks, and hot-reload broadcast for LiveViewConsumer (#4530)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from djust._internal.transport.ws_helpers import (  # noqa: F401
    AbstractSet,
    Any,
    AssignsSnapshot,
    AsyncWebsocketConsumer,
    Awaitable,
    BackgroundRender,
    CONTAINER_TYPES,
    Callable,
    ConnectionRateLimiter,
    ConsumerTurnPort,
    ContextManager,
    Deque,
    Dict,
    DjangoJSONEncoder,
    Hashable,
    List,
    MOUNT_VERBS,
    NamedTuple,
    Optional,
    OutboundBuffer,
    PRESENCE_AUTH_INTERVAL_S,
    PROTOCOL_CLOSE_CODE,
    PROTOCOL_FIELD,
    PROTOCOL_VERSION,
    Set,
    Tuple,
    Turn,
    ViewLane,
    ViewSlot,
    WS_CLOSE_SLOW_CONSUMER,
    _ACTIVE_VIEW,
    _CLOSE_FLUSH_TIMEOUT_S,
    _CURRENT_EVENT,
    _IMMUTABLE_TYPES,
    _MAX_DEFERRED_PUSHES,
    _OffloadedTurn,
    _SERVER_TURN_LOCK_WAIT_S,
    _UPLOAD_EXPIRY_TASKS,
    _UPLOAD_FAILED,
    _UPLOAD_FINISHED,
    _UPLOAD_PROGRESS,
    _UPLOAD_STARTED,
    _acquire_render_lock,
    _bind_tenant,
    _binds_tenant_of,
    _check_event_security,
    _clear_live_handles,
    _compute_changed_keys,
    _consumer_turn,
    _discard_baseline,
    _echoed_ref,
    _emit_full_html_update,
    _emit_liveview_server_error,
    _ensure_handler_rate_limit,
    _flush_states_of,
    _frame_size,
    _host_in_allowed_hosts,
    _is_allowed_origin,
    _is_send_after_close_error,
    _live_upload_entry,
    _log_flush_answer_failure,
    _per_turn,
    _post_only_rules_deny,
    _presence_clock,
    _real_consumer,
    _resolve_skip_render,
    _safe_error,
    _shared_render,
    _should_expose_timing,
    _snapshot_assigns,
    _tenant_context,
    _validate_mount_url,
    asyncio,
    broadcast_render_text,
    call_async_result,
    changed_keys_after,
    collections,
    contextlib,
    deep_fingerprint,
    djust_config,
    fast_json_loads,
    fingerprints_by_content,
    frame_protocol_ok,
    full_html_update,
    functools,
    handle_exception,
    hotreload_logger,
    inspect,
    ip_tracker,
    json,
    legacy_ws_cooldown,
    liveview_server_error,
    logger,
    logging,
    msgpack,
    native_digest,
    object_leaf,
    outbound_buffer_limit,
    owned_diagnostic_scope,
    reconcile_child_render,
    recorded_child_render,
    reload_frame,
    render_background,
    render_background_sync,
    render_embedded_child_html,
    run_turn,
    sanitize_for_log,
    settle_render_operation,
    snapshot_delivers_nothing,
    sync_to_async,
    time,
    turn_serial,
    uuid,
    valid_target_id,
    validated_host_from_scope,
    warn_fingerprint_truncated,
    weakref,
    zlib,
)

if TYPE_CHECKING:
    from djust._internal.transport.server_turn import ServerWork


class _ConsumerPushMixin:
    """Server push, presence, db_notify, ticks, and hot-reload broadcast for LiveViewConsumer (#4530)."""

    _push_drain_task: Optional["asyncio.Task[None]"]

    async def presence_event(self, event: Dict[str, Any]) -> None:
        """
        Handle presence-related events from the channel layer.

        These events are broadcasted to all users in a presence group. They are
        forwarded only while this connection has a mounted view; with none (the
        mount was refused or never happened) the event is dropped. With several
        views mounted, it is forwarded for each that joined the group (#3252).
        """
        for consumer in self._channel_targets(event):
            # The presence payload is data the viewer may no longer be entitled
            # to: each delivery is a ``push``/``presence`` turn (ADR-044) for THE
            # VIEW THAT RECEIVES THE FRAME (the page view or a slot's stand-in),
            # authorized against the stored session (throttled, see
            # ``_authorize_presence_turn``) and gated by app middleware.
            await consumer._deliver_presence_event(consumer.view_instance, event)

    @_consumer_turn("push", "presence", locked=False)
    async def _deliver_presence_event(self, view: Any, event: Dict[str, Any]) -> None:
        """Send one presence frame to this view's client (a ``push`` turn)."""
        if self.view_instance is not view:
            return
        if not await self._authorize_presence_turn(view):
            return
        await self.send_json(
            {
                "type": "presence_event",
                "event": event.get("event", ""),
                "payload": event.get("payload", {}),
            }
        )

    async def djust_state_flush(self, event: Dict[str, Any]) -> None:
        """A reconnect of a tab this socket holds unsaved state for asks for it
        to be saved now (#4164 item 1, :mod:`djust._state_flush_request`)."""
        runtime = getattr(self, "_runtime", None)
        answer = getattr(runtime, "answer_flush_request", None)
        if not callable(answer):
            return
        # Not awaited here: Channels dispatches this socket's messages one at a
        # time, and the flush waits for the turn locks and the save.
        task = asyncio.ensure_future(answer())
        answers: Set["asyncio.Future[Any]"] = getattr(self, "_djust_flush_answers", None) or set()
        self._djust_flush_answers = answers
        answers.add(task)
        task.add_done_callback(answers.discard)
        task.add_done_callback(_log_flush_answer_failure)

    async def server_push(self, event: Dict[str, Any]) -> None:
        """
        Handle a server-push message from the channel layer.

        Called when external code (Celery tasks, management commands, etc.)
        sends an update via push_to_view(). The push is applied to the views
        that joined the group it was sent to (#3252): the view of that path
        among those mounted on the socket, each in its own turn.
        """
        for consumer in self._channel_targets(event):
            await type(self)._server_push_to_view(consumer, event)

    async def _server_push_to_view(self, event: Dict[str, Any]) -> None:
        """
        Apply a server-push message to the view ``self`` runs (the consumer's
        page view, or a slot through its stand-in).

        Event sequencing: acquires _render_lock to serialize with tick and
        event handlers. Yields to user events: a push that finds the session
        busy (a user event or background result in progress, or the lock held
        past 0.1 s) is deferred, not dropped, and replayed in order once the
        lock frees (#3001). Before #3001 it was dropped, so the last push of a
        change could leave a viewer on stale state indefinitely.
        Tags updates with source="broadcast" so the client can buffer them.

        Args:
            event: Channel layer event with optional 'state', 'handler', 'payload'
        """
        if not self.view_instance:
            return
        view = self.view_instance
        _shared_render.arrived(event)

        from djust.push import push_tenant_matches

        if not push_tenant_matches(view, event):
            # Stamped for another tenant: not this view's push, whichever
            # group carried it here.
            logger.debug(
                "[djust] server_push on %s dropped — stamped for another tenant",
                view.__class__.__name__,
            )
            return

        try:
            # Skip our OWN self-broadcast (#1677): when a handler on THIS
            # session pushed to its own view, the originating session already
            # got the state via its direct event response. Re-rendering for the
            # redundant self-broadcast bumps the VDOM version, which under rapid
            # event bursts arrives non-sequentially at the client and triggers a
            # full-HTML recovery storm + intermittent reconnect. Other sessions
            # (sender_channel != ours) and external pushes (sender_channel is
            # None — Celery, cross-view, etc.) are unaffected.
            sender_channel = event.get("sender_channel")
            if sender_channel and sender_channel == self._origin_token():
                logger.debug(
                    "[djust] server_push on %s skipped — own self-broadcast (#1677)",
                    self.view_instance.__class__.__name__,
                )
                return

            # Yield to user events (#560) without losing the push (#3001):
            # while a user event is being processed, or while earlier pushes
            # are still queued (order), queue this one.
            if self._processing_user_event or getattr(self, "_deferred_pushes", None):
                logger.debug(
                    "[djust] server_push on %s deferred — session busy",
                    self.view_instance.__class__.__name__,
                )
                self._defer_server_push(event, owner=view)
                return

            # Acquire render lock with timeout to serialize with tick/event
            # renders. Use same 0.1s timeout as tick loop.
            try:
                await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
            except asyncio.TimeoutError:
                logger.debug(
                    "[djust] server_push on %s deferred — render lock held",
                    self.view_instance.__class__.__name__,
                )
                self._defer_server_push(event, owner=view)
                return

        except Exception as e:
            self._log_view_hook_failure(view, e, "Error in server_push: %s", e, traceback=True)
            return

        await self._run_server_push_turn(view, event)

    @_binds_tenant_of(lambda self, view, *events: view)
    @_consumer_turn("push", "server_push", releases_lock=True)
    async def _run_server_push_turn(self, view: Any, *events: Dict[str, Any]) -> None:
        """Apply pushes to the view, render once and send. Caller holds the lock.

        One ``push``/``server_push`` turn (ADR-044): the turn-middleware chain
        runs first; a refused turn applies nothing (the lock is still released).

        Always releases ``_render_lock``. The direct path passes one push;
        the deferred-push drain (#3001) passes every push queued while the
        session was busy, so a backlog costs one render, not one per push.
        Each push's hook runs in arrival order with the same guards; a hook
        that raises is logged and skipped. The turn renders unless every
        applied hook asked to skip (``_skip_render``), and sends nothing if
        every hook raised. ``view`` is the owner the pushes were addressed to,
        captured before the lock wait; if another view replaced it meanwhile,
        nothing is applied.
        """
        from djust._internal.transport.server_turn import PushWork

        _shared_render.expect(view, events)
        try:
            await self._locked_server_turn(view, PushWork(events))
        except Exception as e:  # noqa: BLE001
            self._log_view_hook_failure(view, e, "Error in server_push: %s", e, traceback=True)
        finally:
            _shared_render.settle(view)

    async def _locked_server_turn(self, view: Any, work: "ServerWork") -> bool:
        """Run a server-originated turn under the render lock the caller took.

        The turn is :func:`djust._server_turn.run_server_turn`. Whatever it
        raises, the lock is released, and then the ``start_async`` work its
        hooks queued is started (#2955). Whether a frame was sent.
        """
        from djust._internal.transport.server_turn import run_server_turn

        try:
            return await run_server_turn(self, view, work)
        finally:
            self._end_explicit_turn(view)
            self._render_lock.release()
            if work.ran and self.view_instance is view:
                await self._dispatch_async_work(event_name=None)

    # What ``run_server_turn`` asks of a socket (``_server_turn.ServerTurnPort``).

    async def _start_server_turn(self, view: Any, work: "ServerWork") -> bool:
        """Authorize the turn and run its hooks: in one worker hop with the
        render when the pool can take them, else each from the loop."""
        from djust.worker_pool import offload_enabled

        if offload_enabled():
            if work.fits_one_hop(view):
                work.offloaded = await self._run_offloaded_turn(view, work)
                return work.offloaded is not None
            # ``dispatch`` skipped Channels' per-message DB-connection check
            # (#3074), so it runs here, once, before a hook touches the DB.
            from channels.db import aclose_old_connections

            await aclose_old_connections()
            if self.view_instance is not view:
                return False
        if not await self._authorize_explicit_consumer_turn(view):
            return False
        await work.run(self, view)
        return True

    async def _sync_server_turn_groups(self, view: Any) -> None:
        """A hook that changed ``push_scope`` moves the session's scoped-push
        groups under the render lock (#3004)."""
        from djust.push import sync_push_scope_groups

        await sync_push_scope_groups(self, view)

    async def _send_server_turn(self, view: Any, work: "ServerWork") -> bool:
        if work.offloaded is not None:
            rendered = await self._finish_offloaded_render(view, work.offloaded)
        else:
            rendered = await self._render_background(view)
        if rendered is None:
            return False
        await self._send_background_render(rendered, work.frame)
        return True

    async def _run_offloaded_turn(
        self, view: Any, work: "ServerWork"
    ) -> Optional["_OffloadedTurn"]:
        """Run one server-originated turn in ONE worker hop (#3074, #4152, #4166).

        On the session's thread, in a single ``sync_to_async`` hop, instead of
        one hop per hook, one for the render and one for the connection check:
        Django's stale DB-connection check; a fresh authorization of the root
        (ADR-038; a refusal runs nothing else); the turn's hooks; then, when
        one completed and asked for a render, the render and diff.

        Returns None when the root was refused (the denial has been sent).
        Raises what the hooks raised; a render that raised is returned, for
        :meth:`_finish_offloaded_render`, which the caller finishes with. A
        cancelled hop drops the diff baseline, since its render may have run.
        The caller holds the render lock.
        """
        runtime = getattr(self, "_runtime", None)
        tenant = getattr(view, "_tenant", None)

        def turn() -> Optional[_OffloadedTurn]:
            from django.db import close_old_connections

            close_old_connections()
            # One fresh authority for the whole turn (ADR-038 E3-3),
            # before any hook, as a turn run from the loop does.
            try:
                if runtime is None:
                    raise PermissionError("no runtime owns this view")
                runtime.authorize_explicit_turn_sync(view)
            except Exception:  # noqa: BLE001 — never stringified
                return None
            work.run_sync(self, view)
            rendered: Any = None
            render_error: Optional[BaseException] = None
            if work.ran and work.render and self.view_instance is view:
                try:
                    with _tenant_context(tenant):
                        rendered = render_background_sync(view, runtime) or False
                except Exception as exc:  # noqa: BLE001 - re-raised on the loop
                    render_error = exc
            return _OffloadedTurn(rendered, render_error)

        try:
            result = await settle_render_operation(sync_to_async(turn)())
        except asyncio.CancelledError:
            _discard_baseline(view)
            raise
        if result is None:
            await self._deny_explicit_consumer_turn(view)
        return result

    async def _finish_offloaded_render(
        self, view: Any, result: "_OffloadedTurn"
    ) -> Optional[BackgroundRender]:
        """The loop-side tail of an offloaded turn that asked for a render.

        The root's declared state is committed before the frame. The
        stock turn commits before it renders, so a render that raised still
        leaves the hooks' state saved: commit before that error surfaces too.
        The render already ran in the hop, so a commit that fails or is
        deferred withholds the frame and discards the unseen diff baseline
        (the next update is full HTML), as a withheld stock frame does.
        Returns the render to send, or None when there is nothing to send.
        """
        runtime = getattr(self, "_runtime", None)
        rendered: Any = result.rendered
        snapshot_fields: Dict[str, Any] = {}
        if self.view_instance is view:
            committed = await self._commit_explicit_background_turn(view)
            if committed is None:
                if rendered:
                    _discard_baseline(view)
                return None
            snapshot_fields = committed
        if result.render_error is not None:
            raise result.render_error
        if self.view_instance is not view or rendered is None:
            return None  # the view was replaced before (or after) the render
        if rendered is False:
            logger.warning("Background render parameter contracts unavailable")
            await self.send_error(
                "Render parameter contracts unavailable.",
                code="render_error",
                source="async",
                _exc_info=(None, None, None),
            )
            return None
        if rendered.send_fields and runtime is not None:
            runtime._parameter_contracts_active = True
        if snapshot_fields:
            from dataclasses import replace

            rendered = replace(
                rendered, send_fields={**rendered.send_fields, "snapshot_fields": snapshot_fields}
            )
        final: BackgroundRender = rendered
        return final

    async def _commit_explicit_background_turn(self, view: Any) -> Optional[Dict[str, Any]]:
        """Commit a server-originated turn on an explicit root, before its frame.

        Persists declared state under the turn's authorized request and, when
        it committed, refreshes the client's signed snapshot (ADR-038 E3,
        decided 2026-09-22). Returns the snapshot fields to send with the
        frame, or None when the frame must be withheld (the commit failed or
        was deferred and has told the client, or the view was replaced). Pops
        the authorized request either way. Shared by :meth:`_render_background`
        and the worker-pool push turn, whose render already ran in its hop
        (#4152).
        """
        runtime = getattr(self, "_runtime", None)
        snapshot_fields: Dict[str, Any] = {}
        try:
            committed = runtime is not None and await runtime.commit_explicit_turn(
                view, source="async"
            )
            if committed and runtime is not None:
                snapshot_fields = await runtime._explicit_event_snapshot(view)
        finally:
            self._end_explicit_turn(view)
        if not committed or self.view_instance is not view:
            return None
        return snapshot_fields

    async def _send_background_render(
        self, rendered: BackgroundRender, frame: Dict[str, Any]
    ) -> None:
        """Send a server-originated turn's render, tagged with ``frame``.

        A broadcast's Rust patch JSON is spliced into the frame when the frame
        carries nothing else. It is then the same JSON object ``_send_update``
        builds (:func:`broadcast_render_text`), without a ``fast_json_loads`` +
        ``json.dumps`` round trip of the patches on the event loop. Anything
        that adds fields (DEBUG's debug payload, parameter contracts, a signed
        snapshot) takes ``_send_update``. One wire version per frame, allocated
        (and recovery armed with the pre-strip HTML, #1817) before any branch.
        """
        html, patches = rendered.html, rendered.patches
        version = self._next_version_armed(html)
        if patches is None:
            await self._send_update(
                html=rendered.content, version=version, **frame, **rendered.send_fields
            )
            return
        if isinstance(patches, str) and frame.get("broadcast") and not rendered.send_fields:
            from django.conf import settings

            if not getattr(settings, "DEBUG", False):
                # ``_send_frame`` is the socket's own chokepoint and does not
                # go through a slot's ``send_json``, so the frame of a view
                # beside the page view is addressed here (#3692); a frame
                # without it is applied to the page's container.
                from djust._internal.render.render_frame import raise_collected

                target = getattr(self, "target_id", None)
                errors: List[BaseException] = []
                await self._send_frame(
                    text_data=broadcast_render_text(
                        patches, version, target, await self._broadcast_effects(errors)
                    )
                )
                raise_collected(errors)
                await self._finish_turn_effects()
                return
        if isinstance(patches, str):
            patches = fast_json_loads(patches)
        await self._send_update(patches=patches, version=version, **frame, **rendered.send_fields)

    async def _broadcast_effects(
        self, errors: Optional[List[BaseException]] = None
    ) -> List[Dict[str, Any]]:
        from djust._internal.render.render_frame import adrain_effects

        return await adrain_effects(self.view_instance, errors=errors)

    @staticmethod
    def _prepare_server_push(
        view: Any, event: Dict[str, Any]
    ) -> Optional[Tuple[Callable[..., Any], Dict[str, Any]]]:
        """Apply one push's ``state``; return its allowed handler and payload.

        Synchronous so the offloaded push turn (#3074) can run it on the
        session's worker thread; :meth:`_apply_server_push` runs it on the
        loop and calls the handler through ``call_hook`` (an ``async def``
        hook on the loop, a sync one through ``sync_to_async``).
        """
        # Apply state updates before handler call so the handler can read
        # the new values. _sync_state_to_rust runs after both to push the
        # final Python state to Rust for rendering.
        state = event.get("state")
        if state and isinstance(state, dict):
            # Apply via safe_setattr — the same guard every other
            # state-restore sink uses (snapshot restore at ~:2311,
            # mixins/request.py). A channel-layer
            # attacker (the framework's own stated threat model, see the
            # restricted handler path just below) must NOT be able to
            # overwrite dunders (__class__/__init__), framework internals
            # (_framework_attrs/_components/_rust_view), or private `_`
            # state via mass assignment (#F21, CWE-915/CWE-913).
            from djust.security import safe_setattr

            for key, value in state.items():
                safe_setattr(view, key, value, allow_private=False)

        # Call handler if specified — restricted to handle_* prefixed,
        # @event_handler-decorated or @push_handler-marked methods to prevent
        # arbitrary method calls if an attacker gains access to the channel
        # layer backend.
        handler_name = event.get("handler")
        if handler_name:
            handler_fn = getattr(view, handler_name, None)
            if handler_fn and callable(handler_fn):
                from djust.decorators import is_event_handler, is_push_only

                if not (
                    handler_name.startswith("handle_")
                    or is_event_handler(handler_fn)
                    or is_push_only(view, handler_name, handler_fn)
                ):
                    logger.warning(
                        "server_push: blocked handler %r — must be handle_*, "
                        "@event_handler or @push_handler",
                        handler_name,
                    )
                else:
                    return handler_fn, event.get("payload") or {}
        return None

    def _defer_server_push(self, event: Dict[str, Any], owner: Any = _ACTIVE_VIEW) -> None:
        """Queue a push that found the session busy, and make sure a drain runs.

        An identical push already waiting is superseded, not repeated: the
        queue keeps one entry per distinct push, at the position of its
        latest arrival. Without this a push stream faster than the render
        (a 100 ms room clock) would keep the queue full and the viewer
        seconds behind for good; repeated identical pushes coalesce the way
        ticks do. The queue is also bounded; past the bound the OLDEST push
        is dropped, so the most recent state still arrives (#3001). Each
        entry remembers the view it was addressed to: a push queued before a
        live_redirect or disconnect is dropped rather than applied to a
        different view.
        """
        queue = getattr(self, "_deferred_pushes", None)
        if queue is None:
            queue = self._deferred_pushes = collections.deque(maxlen=_MAX_DEFERRED_PUSHES)
        # ``owner`` is the view the push was addressed to, captured before any
        # lock wait: a view swapped in meanwhile must not receive it.
        view = self.view_instance if owner is _ACTIVE_VIEW else owner
        for queued in list(queue):
            if queued[0] is view and queued[1] == event:
                queue.remove(queued)
                _shared_render.superseded(event)
        if len(queue) == queue.maxlen:
            logger.debug("[djust] deferred server_push queue full — dropping the oldest")
        queue.append((view, event))
        task = getattr(self, "_push_drain_task", None)
        if task is None or task.done():
            self._push_drain_task = asyncio.ensure_future(self._drain_deferred_pushes())

    async def _drain_deferred_pushes(self) -> None:
        """Replay this view's deferred pushes in order, each as soon as its lock frees.

        Each view has its own queue and drain (#3252): a push waits only for the
        view it is addressed to.
        """
        from djust.push import push_tenant_matches

        queue = self._deferred_pushes
        while queue:
            # Unbounded wait is right here: this runs in its own task, not in
            # the dispatch loop, so it blocks nothing; whoever holds the lock
            # (a user event, a background result, a tick) releases it.
            await self._render_lock.acquire()
            # Take what is queued for the view mounted now: one turn, one
            # render (#3001). Entries for a view that has since been replaced
            # are dropped.
            view = self.view_instance
            events: List[Dict[str, Any]] = []
            for queued_view, event in list(queue):
                queue.remove((queued_view, event))
                if view is None or queued_view is not view:
                    continue
                # Check the tenant again, as on arrival: the turn that held
                # the lock may have moved the view to another tenant
                # (set_tenant()) after the push was queued.
                if not push_tenant_matches(view, event):
                    logger.debug(
                        "[djust] server_push on %s dropped — stamped for another tenant",
                        view.__class__.__name__,
                    )
                    continue
                events.append(event)
            if not events:
                self._render_lock.release()
                continue
            # A view beside the page view runs on a stand-in: the turn is the
            # consumer's code, with the stand-in as ``self``.
            owner_class: Any = type(getattr(self, "_slot_consumer", self))
            await owner_class._run_server_push_turn(self, view, *events)

    def _cancel_deferred_pushes(self, view: Any = None) -> None:
        """Drop queued pushes and stop the drains (disconnect / view teardown).

        With ``view``, only the pushes queued for that view go; the drains keep
        running. Covers the page view and every view beside it.
        """
        owners: List[Any] = [self, *(slot.facade for slot in list(self._slot_map().values()))]
        for owner in owners:
            owner._cancel_own_deferred_pushes(view)

    def _cancel_own_deferred_pushes(self, view: Any = None) -> None:
        """:meth:`_cancel_deferred_pushes` for the one view ``self`` runs."""
        # getattr: test doubles and subclasses may skip __init__.
        queue = getattr(self, "_deferred_pushes", None)
        if view is not None:
            if queue:
                for queued in [q for q in queue if q[0] is view]:
                    queue.remove(queued)
            return
        if queue is not None:
            queue.clear()
        task = getattr(self, "_push_drain_task", None)
        self._push_drain_task = None
        if task is not None and not task.done():
            task.cancel()

    async def client_push_event(self, event: Dict[str, Any]) -> None:
        """
        Handle a direct push_event from the channel layer (via push_event_to_view).

        Sends the event directly to the client without re-rendering. Dropped
        when this connection has no mounted view, like ``server_push``.
        """
        for consumer in self._channel_targets(event):
            await consumer._deliver_client_push_event(consumer.view_instance, event)

    @_consumer_turn("push", "client_push", locked=False)
    async def _deliver_client_push_event(self, view: Any, event: Dict[str, Any]) -> None:
        """Send one ``push_event`` effect to this view's client (a ``push`` turn, ADR-044).

        The payload is data the viewer may no longer be entitled to, so the
        turn is authorized against the stored session first, every time.
        """
        if self.view_instance is not view:
            return
        async with self._render_lock:
            if self.view_instance is not view:
                return
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
            finally:
                self._end_explicit_turn(view)
        from djust._internal.render.render_frame import render_frame

        await self.send_json(
            render_frame(
                source="push",
                effects=[
                    {
                        "kind": "push_event",
                        "event": event.get("event", ""),
                        "payload": event.get("payload", {}),
                    }
                ],
            )
        )

    async def db_notify(self, event: Dict[str, Any]) -> None:
        """Handle a PostgreSQL NOTIFY forwarded by ``PostgresNotifyListener``.

        Each mounted view that subscribed to the channel handles it in its own
        turn (#3252); see :meth:`_db_notify_to_view`.
        """
        channel = event.get("channel", "")
        routed = {**event, "group": f"djust_db_notify_{channel}"}
        for consumer in self._channel_targets(routed):
            await type(self)._db_notify_to_view(consumer, event)

    @_binds_tenant_of(lambda self, event: self.view_instance)
    async def _db_notify_to_view(self, event: Dict[str, Any]) -> None:
        """Handle a PostgreSQL NOTIFY for the view ``self`` runs.

        The listener calls ``group_send("djust_db_notify_<channel>", ...)``
        when a NOTIFY arrives on the wire. Every consumer whose view
        subscribed via ``self.listen(<channel>)`` receives this event.

        Flow:
          1. Dispatch a ``handle_info({"type": "db_notify", ...})`` call on
             the view (runs under the render lock to serialize with
             ticks and user events).
          2. Re-sync state to Rust and emit VDOM patches via the same
             ``source="broadcast"`` path as ``server_push``.

        **Best-effort under contention (#813).** The render lock is acquired
        with a 100ms timeout; if a user event or earlier notification is
        still holding the lock, this db_notify is **silently dropped**
        (debug-logged). The dropped notification does NOT queue — under
        bursty notification streams, some re-renders will be skipped. If
        strict "every notify causes a render" semantics are required,
        de-dupe by primary key in your ``handle_info`` and use
        ``self.server_push`` / ``self.live_patch`` from a handler that
        owns the lock. The tradeoff here is deliberate: NOTIFY messages
        carry no delivery guarantee anyway (Postgres drops them on
        connection failure), and silently dropping contended renders is
        preferable to deadlock or unbounded queue growth.
        """
        if not self.view_instance:
            return
        view = self.view_instance

        _shared_render.arrived(event)
        channel = event.get("channel", "")
        payload = event.get("payload", {})
        message = {"type": "db_notify", "channel": channel, "payload": payload}

        try:
            # Yield to user events: version interleaving is the same risk
            # as server_push (#560).
            if self._processing_user_event:
                logger.debug(
                    "[djust] db_notify on %s skipped — user event in progress",
                    self.view_instance.__class__.__name__,
                )
                return

            try:
                await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
            except asyncio.TimeoutError:
                logger.debug(
                    "[djust] db_notify on %s skipped — render lock held",
                    self.view_instance.__class__.__name__,
                )
                return

            # ``view`` is the owner captured before the lock wait: a view
            # swapped in while waiting must not receive this notification.
            # The rest is one ``push`` turn (ADR-044) and releases the lock.
            _shared_render.expect(view, [event])
            try:
                await self._db_notify_locked(view, message)
            finally:
                _shared_render.settle(view)
        except Exception as e:  # noqa: BLE001
            self._log_view_hook_failure(view, e, "Error in db_notify: %s", e, traceback=True)

    @_consumer_turn("push", "db_notify", releases_lock=True)
    async def _db_notify_locked(self, view: Any, message: Dict[str, Any]) -> None:
        """The locked part of :meth:`_db_notify_to_view` (a ``push``/``db_notify`` turn).

        Caller holds ``_render_lock``; this always releases it.
        """
        from djust._internal.transport.server_turn import NotifyWork

        await self._locked_server_turn(view, NotifyWork(message))

    async def _release_activity_events(self, view: Any) -> None:
        """After a server turn's frame: dispatch the events that waited for an
        activity its hooks made visible (v0.7.0). A no-op when none did."""
        current = self.view_instance
        if current is not None and hasattr(current, "_flush_deferred_activity_events"):
            try:
                from djust.runtime import _owned_descendants

                # Owned embedded children too (#4179): snapshot first, so a
                # child a released handler disposes reaches the ownership check.
                children = _owned_descendants(current)
                await current._flush_deferred_activity_events(self)
                for child in children:
                    if getattr(child, "_deferred_activity_events", None) and hasattr(
                        child, "_flush_deferred_activity_events"
                    ):
                        await child._flush_deferred_activity_events(self)
            except Exception as exc:  # noqa: BLE001
                self._log_view_hook_failure(
                    view,
                    exc,
                    "dj_activity: deferred-event flush raised (server turn)",
                    traceback=True,
                )

    async def _render_background(
        self, view: Any, *, skip_unchanged: bool = False
    ) -> Optional[BackgroundRender]:
        """Capture one background render under the caller's existing render lock.

        The root's turn was authorized at its start; its declared state is
        committed here, before the frame, and a failed save withholds the
        render (ADR-038 E3).

        ``skip_unchanged`` (async results, #4123): when nothing the template
        reads changed since the last render and the frame's snapshot fields
        would tell the page nothing new, nothing is rendered and the result is
        ``unchanged``: the caller sends no frame. The client's loading state
        ends with the batch's ``async_complete`` (#4309), not with this frame.
        """
        if self.view_instance is not view:
            return None
        runtime = getattr(self, "_runtime", None)
        snapshot_fields: Dict[str, Any] = {}
        serial_before = turn_serial(view) if skip_unchanged else None
        committed = await self._commit_explicit_background_turn(view)
        if committed is None:
            return None
        snapshot_fields = committed
        skip = skip_unchanged and snapshot_delivers_nothing(snapshot_fields, serial_before)
        with _tenant_context(getattr(view, "_tenant", None)):
            rendered = await render_background(view, runtime, skip_unchanged=skip)
        if self.view_instance is not view:
            return None
        if rendered is not None and rendered.unchanged:
            return rendered
        if rendered is None:
            logger.warning("Background render parameter contracts unavailable")
            await self.send_error(
                "Render parameter contracts unavailable.",
                code="render_error",
                # Error correlation reserves "async" for unsolicited errors:
                # tick/broadcast sources are only categories for render frames.
                source="async",
                _exc_info=(None, None, None),
            )
            return None
        if rendered.send_fields and runtime is not None:
            runtime._parameter_contracts_active = True
        if snapshot_fields:
            from dataclasses import replace

            rendered = replace(
                rendered, send_fields={**rendered.send_fields, "snapshot_fields": snapshot_fields}
            )
        return rendered

    async def _run_tick(self, interval: float) -> None:
        """
        Periodic tick loop. Calls :meth:`_tick_once` every ``interval``
        seconds until the view goes away or the task is cancelled.

        The loop is deliberately this thin: everything that decides whether a
        tick renders and sends lives in :meth:`_tick_once`, which a test can
        drive directly instead of waiting on a real timer. The end-to-end test
        that waited for a real 50ms tick to fire was flaky under CPU load — the
        first render can exceed the sampling window, so a pass/fail gate on it
        is a wall-clock race (#2124, the class canonized by #1795 / #1830).
        """
        # The view this loop ticks for. The runtime starts the task inside its
        # mount, after assigning the view to itself but before the consumer
        # reads it back (#2945).
        runtime = getattr(self, "_runtime", None)
        own_view = getattr(runtime, "view_instance", None)
        if own_view is None:
            own_view = self.view_instance
        try:
            while True:
                await asyncio.sleep(interval)
                # The socket is gone: stop, whatever view_instance says. A
                # consumer whose disconnect() never ran would otherwise tick
                # (and heartbeat presence) forever (#3000).
                if getattr(self, "_ws_close_sent", False):
                    break
                view = self.view_instance
                if own_view is not None and view is not None and view is not own_view:
                    # Another view was mounted on this socket; it has its own
                    # tick task.
                    break
                if not view:
                    # Not read back yet: wait for the next beat while the
                    # runtime still holds our mounting view, instead of
                    # stopping for good (#2945). A refused mount, a teardown
                    # or a disconnect clears or replaces the runtime's view,
                    # so the loop still stops then.
                    if own_view is not None and getattr(runtime, "view_instance", None) is own_view:
                        continue
                    break
                try:
                    await self._tick_once()
                except Exception as e:
                    self._log_view_hook_failure(
                        view, e, "Error in tick handler: %s", e, traceback=True
                    )
        except asyncio.CancelledError:
            pass  # Normal shutdown path when tick loop is cancelled

    async def _tick_once(self) -> bool:
        """One tick iteration: run ``handle_tick``, render, send. Returns
        whether a patch or full-HTML frame was actually sent.

        Event sequencing (#560):
        - Skips render when handle_tick() doesn't change any public assigns
        - Skips render (and the second ``_snapshot_assigns`` call) when
          ``handle_tick()`` sets ``_skip_render = True``, via the shared
          ``_resolve_skip_render`` decision also used by server_push /
          db_notify / the runtime event spine (#2834, #2822) so a tick
          handler that knows it changed nothing (e.g. an early return for a
          non-host session) doesn't pay for change-detection fingerprinting
          it already knows is a no-op. ``_force_full_html`` (#1981) always
          wins over ``_skip_render`` — on every path, not just here.
        - Acquires _render_lock to serialize with event handlers
        - Yields to user events: if a user event is being processed, the
          tick is skipped instead of blocking
        - Tags tick updates with source="tick" so the client can buffer
          them during pending user event round-trips

        Every early return here is a SKIP, not a stop — the caller keeps
        ticking. The one condition that stops the loop (no view instance) is
        checked by the caller, so calling this directly with no view is a
        no-op rather than a crash.
        """
        if not self.view_instance:
            return False
        view = self.view_instance

        # User events take priority over ticks (#560). If a user event is
        # currently being processed, skip this tick entirely — the next tick
        # interval will pick up any changes. This prevents version
        # interleaving.
        if self._processing_user_event:
            logger.debug(
                "[djust] Tick on %s deferred — user event in progress",
                self.view_instance.__class__.__name__,
            )
            return False

        # Acquire render lock to serialize with event handlers. Use a short
        # timeout so ticks don't block indefinitely if an event handler is
        # slow.
        try:
            await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
        except asyncio.TimeoutError:
            logger.debug(
                "[djust] Tick on %s skipped — render lock held",
                self.view_instance.__class__.__name__,
            )
            return False

        # ``view`` is the owner captured before the lock wait: a view swapped
        # in while waiting must not be ticked by this task. The rest of the
        # tick is one ``push`` turn (ADR-044) and releases the lock.
        return bool(await self._tick_locked(view))

    @_consumer_turn("push", "tick", releases_lock=True)
    async def _tick_locked(self, view: Any) -> bool:
        """The locked part of :meth:`_tick_once` (a ``push``/``tick`` turn).

        Caller holds ``_render_lock``; this always releases it.
        """
        from djust._internal.transport.server_turn import TickWork

        return await self._locked_server_turn(view, TickWork())

    @classmethod
    async def broadcast_reload(cls, file_path: str) -> None:
        """
        Broadcast a reload message to all connected clients.

        This is called by the hot reload file watcher when files change.

        Args:
            file_path: Path of the file that changed
        """
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer:
            await channel_layer.group_send(
                "djust_hotreload",
                {
                    "type": "hotreload",
                    "file": file_path,
                },
            )
