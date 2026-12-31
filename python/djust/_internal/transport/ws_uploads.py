"""File upload handling methods for LiveViewConsumer (#4530)."""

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
    pass


class _ConsumerUploadsMixin:
    """File upload handling methods for LiveViewConsumer (#4530)."""

    _lane: Optional["ViewLane"]

    def _scope_session_key(self) -> Optional[str]:
        """Django session key of this connection, or None when it has none.

        Identifies the owner of a resumable upload: recorded at
        ``upload_register`` and compared at ``upload_resume`` (and by the
        HTTP ``UploadStatusView``, which reads the same cookie session).
        """
        try:
            session = self.scope.get("session") if hasattr(self, "scope") else None
            if session is not None:
                # Channels' SessionMiddlewareStack makes the key available by
                # the time the WS message loop is running.
                key = getattr(session, "session_key", None)
                return key if isinstance(key, str) and key else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("failed to read the session key: %s", exc)
        return None

    def _upload_owner(self) -> Optional[Dict[str, str]]:
        """The owner an upload registered here is bound to: the explicit mount
        binding's principal and view (#4175). None when the connection has no
        mount binding (its key is the session alone)."""
        from djust.uploads.resumable import upload_owner

        runtime = getattr(self, "_runtime", None)
        binding = getattr(runtime, "_explicit_mount_binding", None)
        return upload_owner(binding) if binding is not None else None

    async def _authorize_upload(self, every_time: bool = True) -> bool:
        """An upload frame needs the authority of an event: a session that ended
        (logout, revoked access) uploads nothing more.

        Chunks come by the hundred, so ``every_time=False`` checks them at most
        once per ``PRESENCE_AUTH_INTERVAL_S``, as :meth:`_authorize_presence_turn`
        does, and under the render lock for the same reason: a refusal releases
        the view.
        """
        view = self.view_instance
        if view is None:
            return False
        if getattr(getattr(self, "_runtime", None), "_explicit_mount_binding", None) is None:
            return True  # mounted without a session to check
        last = self._upload_authorized_at
        if (
            not every_time
            and last is not None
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
        self._upload_authorized_at = (weakref.ref(view), _presence_clock()) if allowed else None
        return allowed

    async def _handle_upload_register(self, data: Dict[str, Any]) -> None:
        """Handle upload_register message: client announces a file to upload."""
        if not self.view_instance:
            await self.send_error("View not mounted")
            return

        if (
            not hasattr(self.view_instance, "_upload_manager")
            or not self.view_instance._upload_manager
        ):
            await self.send_error("No uploads configured for this view")
            return

        # An upload is part of an event on HTTP (a POST through the view's
        # post()): what only post() runs applies to it as to every event.
        if await _post_only_rules_deny(self.view_instance):
            await self.send_error("Permission denied", code="permission_denied")
            return
        if not await self._authorize_upload():
            return

        mgr = self.view_instance._upload_manager
        # Uploads past their ``timeout=`` free their places first (#4118).
        await self._expire_overdue_uploads(mgr)
        ref = data.get("ref", "")
        replaced = _live_upload_entry(mgr, ref) if isinstance(ref, str) else None
        entry = mgr.register_entry(
            upload_name=data.get("upload_name", ""),
            ref=data.get("ref", ""),
            client_name=data.get("client_name", ""),
            client_type=data.get("client_type", ""),
            client_size=data.get("client_size", 0),
            session_key=self._scope_session_key(),
            owner=self._upload_owner(),
        )

        if entry:
            self._arm_upload_deadline(mgr, entry.ref)
            await self.send_json(
                {
                    "type": "upload_registered",
                    "ref": entry.ref,
                    "upload_name": entry.upload_name,
                }
            )
            if replaced is not None and replaced is not entry:
                # A second register of a ref replaced the started upload: that
                # one ends here (#4312).
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, replaced, "error")
            await self._run_upload_hook(mgr, _UPLOAD_STARTED, entry)
        else:
            await self.send_error("Upload rejected (check file type, size, or max entries)")

    async def _handle_upload_resume(self, data: Dict[str, Any]) -> None:
        """Handle ``upload_resume`` — client-initiated resume of an
        upload whose state survived a WebSocket disconnect (#821 /
        ADR-010).

        Client payload:

            {"type": "upload_resume", "ref": "<upload_id>"}

        Reply (always a ``upload_resumed`` JSON message with one of
        three ``status`` values):

            {"type": "upload_resumed", "ref": "...",
             "status": "resumed" | "not_found" | "locked",
             "bytes_received": N, "chunks_received": [0, 1, 2, ...]}

        Owner-scoped access: the state entry's stored ``session_key`` must
        be present and match the current WS session and, for an explicit
        view, its stored owner must match this connection's mount binding
        (principal and view, #4175), else we reply ``not_found`` (same
        response as missing, so the reply does not reveal whether the id
        exists).
        """
        from djust.uploads.resumable import resolve_resume_request

        upload_id = data.get("ref") or data.get("upload_id")
        if not upload_id or not isinstance(upload_id, str):
            await self.send_error("upload_resume requires a ref")
            return
        if self.view_instance is not None and not await self._authorize_upload():
            return
        resumed_entry = None

        session_key = self._scope_session_key()
        owner = self._upload_owner()

        # Active-ref check: is another in-flight upload using this id?
        active = False
        try:
            if self.view_instance and hasattr(self.view_instance, "_upload_manager"):
                mgr = self.view_instance._upload_manager
                if mgr is not None:
                    existing = mgr._entries.get(upload_id)
                    if existing and not existing._complete and not existing._error:
                        active = True
        except Exception:  # noqa: BLE001
            # Defensive — resume must never crash the consumer.
            logger.exception("upload_resume: active-ref check failed")

        # Snapshot the current ``active`` value into the ref-check callable
        # (mypy cannot infer a defaulted-param lambda, so use a typed nested def;
        # the default-arg capture preserves the original snapshot-at-build intent).
        def _active_ref(_uid: str, _a: bool = active) -> bool:
            return _a

        payload = resolve_resume_request(
            upload_id=upload_id,
            session_key=session_key,
            active_refs=_active_ref,
            owner=owner,
        )
        if (
            payload.get("status") == "resumed"
            and self.view_instance is not None
            and await _post_only_rules_deny(self.view_instance)
        ):
            # What only the view's post() runs applies to uploads too.
            payload = {
                "type": "upload_resumed",
                "ref": upload_id,
                "status": "not_found",
                "bytes_received": 0,
                "chunks_received": [],
            }
        if payload.get("status") == "resumed":
            # The state entry only says which chunks arrived; the chunks still
            # to come need the upload's live writer. Re-attach the upload
            # suspended when the old session closed (#2972). Without it — a
            # different process, an expired window, no matching slot — answer
            # not_found so the client restarts instead of sending chunks
            # nothing will accept.
            mgr = (
                getattr(self.view_instance, "_upload_manager", None) if self.view_instance else None
            )
            resumed = None
            try:
                if mgr is not None:
                    # Off the event loop: re-attaching may abort expired
                    # suspended uploads, which can be network I/O (S3).
                    resumed = await sync_to_async(mgr.resume_entry)(
                        upload_id, session_key, owner=owner
                    )
            except Exception:  # noqa: BLE001 — resume must never crash the consumer
                logger.exception("upload_resume: re-attaching the upload failed")
            if resumed is not None:
                self._arm_upload_deadline(mgr, upload_id)
                resumed_entry = resumed
            else:
                payload = {
                    "type": "upload_resumed",
                    "ref": upload_id,
                    "status": "not_found",
                    "bytes_received": 0,
                    "chunks_received": [],
                }
        await self.send_json(payload)
        if resumed_entry is not None:
            # A resumed upload starts again for the view too (#4312).
            await self._run_upload_hook(mgr, _UPLOAD_STARTED, resumed_entry)

    async def _handle_upload_frame(self, data: bytes) -> None:
        """Handle binary upload frame (chunk, complete, cancel)."""
        from djust.uploads import parse_upload_frame

        frame = parse_upload_frame(data)
        if not frame:
            if self.view_instance and hasattr(self.view_instance, "_upload_manager"):
                logger.warning("Invalid upload frame received")
            return

        ref = frame["ref"]
        aborted_owner = (getattr(self, "_aborted_uploads", None) or {}).get(ref)
        if aborted_owner is not None:
            # Do not route a late frame to the page's manager: its completion
            # cleanup would erase the marker before a queued register can
            # cancel this upload on its actual owner.
            from djust.uploads import build_progress_message

            message = build_progress_message(ref, 0, "error")
            message["error"] = "The server has stopped this upload."
            await aborted_owner.send_json(message)
            return
        owner = self._known_upload_owner(ref)
        lane = getattr(owner, "_lane", None) if owner is not None else None
        if lane is not None and lane.busy():
            # A view with turns queued or running keeps its uploads in order too:
            # the frames of an upload follow its register on the view's lane, so
            # they are never applied before the register has run (#3252). Only an
            # upload whose ref is known is queued (an unknown ref is answered
            # inline, as it always was), and what is queued is bounded in bytes.
            size = len(frame["data"]) if frame["type"] == "chunk" else 0
            if lane.submit(
                owner._run_lane_item,
                ("_handle_upload_frame_for_view", frame),
                size=size,
                budget=self._upload_queue_budget(),
            ):
                return
            await self._abort_busy_upload(owner, ref)
            return
        owner = owner if owner is not None else self._default_consumer()
        await type(self)._handle_upload_frame_for_view(owner, frame)

    def _upload_burst(self) -> int:
        """``rate_limit.upload_burst``, or its default when that is no positive integer."""
        rate_limit = djust_config.get("rate_limit", {})
        burst = rate_limit.get("upload_burst", 400) if isinstance(rate_limit, dict) else 400
        return burst if type(burst) is int and burst > 0 else 400

    async def _stop_rate_limited_upload(self, data: bytes) -> bool:
        """Stop the upload whose frame the rate limit has just refused.

        False when the frame names no upload of this connection. Else the
        client hears an ``upload_progress`` error for the ref, and what it sent
        before that arrived is ignored (:meth:`_is_rest_of_stopped_upload`).
        """
        from djust.uploads import parse_upload_frame

        frame = parse_upload_frame(data)
        ref = frame["ref"] if frame else None
        owner = self._known_upload_owner(ref)
        if ref is None or owner is None:
            return False
        stopped: Dict[str, int] = getattr(self, "_rate_stopped_uploads", None) or {}
        self._rate_stopped_uploads = stopped
        stopped[ref] = self._upload_burst()
        await self._abort_upload(
            owner, ref, "The upload was sent faster than the server accepts; try again."
        )
        return True

    def _is_rest_of_stopped_upload(self, data: bytes) -> bool:
        """Whether a frame belongs to an upload the rate limit stopped.

        At most ``upload_burst`` frames per stopped upload are ignored this way;
        after that they count toward the limit again, so a client that keeps
        sending is still disconnected.
        """
        stopped: Dict[str, int] = getattr(self, "_rate_stopped_uploads", None) or {}
        if not stopped:
            return False
        from djust.uploads import parse_upload_frame

        frame = parse_upload_frame(data)
        left = stopped.get(frame["ref"], 0) if frame else 0
        if not frame or left <= 0:
            return False
        stopped[frame["ref"]] = left - 1
        return True

    async def _abort_busy_upload(self, owner: Any, ref: str) -> None:
        """A busy view's lane has no room for more of this upload: stop the upload."""
        await self._abort_upload(
            owner, ref, "The view is busy and cannot take more of this upload; try again."
        )

    async def _abort_upload(self, owner: Any, ref: str, reason: str) -> None:
        """Stop the upload ``ref`` of the view ``owner`` runs, telling the client why.

        The client is told (an ``upload_progress`` error for the ref), the upload
        is cancelled if its entry exists (or when its queued register runs), and
        later frames of the ref are answered like those of an unknown upload. The
        upload fails visibly rather than losing chunks.
        """
        from djust.uploads import build_progress_message

        aborted: Dict[str, Any] = getattr(self, "_aborted_uploads", None) or {}
        self._aborted_uploads = aborted
        aborted[ref] = owner
        while len(aborted) > self._MAX_PENDING_UPLOADS:
            aborted.pop(next(iter(aborted)))
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        manager = getattr(owner.view_instance, "_upload_manager", None)
        entries = getattr(manager, "_entries", None)
        stopped = None
        if manager is not None and isinstance(entries, dict) and ref in entries:
            stopped = _live_upload_entry(manager, ref)
            manager.cancel_upload(ref)
        message = build_progress_message(ref, 0, "error")
        message["error"] = reason
        await owner.send_json(message)
        # Queued on the view's lane past its byte budget: a hook is not refused.
        await self._fail_stopped_upload(owner, stopped)

    def _known_upload_owner(self, ref: Any) -> Any:
        """The consumer-like whose view registered the upload ``ref``, or None.

        None for a ref no view knows (never registered, or stopped by
        :meth:`_abort_upload`).
        """
        if ref in (getattr(self, "_aborted_uploads", None) or {}):
            return None
        for consumer in self._view_consumers():
            manager = getattr(consumer.view_instance, "_upload_manager", None)
            entries = getattr(manager, "_entries", None)
            if isinstance(entries, dict) and ref in entries:
                return consumer
        # Registered, but the register is still queued on the view's lane.
        pending = (getattr(self, "_pending_uploads", None) or {}).get(ref)
        if pending is not None and pending.view_instance is not None:
            return pending
        return None

    async def _handle_upload_frame_for_view(self, frame: Dict[str, Any]) -> None:
        """Apply a parsed upload frame to the upload manager of the view ``self`` runs.

        Then runs the view's upload hooks the frame calls for (#4312):
        progress, finished, or failed (``too_large``, ``refused``, ``error``,
        ``cancelled``, ``timeout``).
        """
        from djust.uploads import build_progress_message, upload_failure_reason

        if not self.view_instance or not hasattr(self.view_instance, "_upload_manager"):
            return

        mgr = self.view_instance._upload_manager
        if not mgr:
            return

        ref = frame["ref"]
        if frame["type"] != "cancel" and not await self._authorize_upload(
            every_time=frame["type"] == "complete"
        ):
            return
        # Every frame is checked against the upload's owner (#4175).
        owner = self._upload_owner()

        if mgr.is_overdue(ref):
            # Past its ``timeout=`` (#4118): the timer has not run yet, or
            # could not. The frame is not applied.
            await self._expire_overdue_uploads(mgr)
            return

        # The entry before the frame, and whether it was still live: a hook
        # fires only for what this frame changed (#4312).
        before = mgr._entries.get(ref)
        was_live = before is not None and before.error is None and not before.complete

        if frame["type"] == "chunk":
            # add_chunk() internally dispatches to either the disk-buffer
            # path or (when the upload slot was configured with writer=)
            # the writer's write_chunk() — no disk I/O on the writer path.
            progress = mgr.add_chunk(ref, frame["chunk_index"], frame["data"], owner=owner)
            if progress is not None:
                # Send progress update (throttle to every 10%)
                entry = mgr._entries.get(ref)
                # Each 10% step once: a slow-moving upload (tiny chunks of a
                # large file) or one past its announced size does not repeat
                # a step on every chunk (#4312).
                if entry and entry.next_progress_step():
                    await self.send_json(build_progress_message(ref, progress))
                    config = mgr.get_config(entry.upload_name)
                    if config is not None and config.progress_hook:
                        await self._run_upload_hook(mgr, _UPLOAD_PROGRESS, entry)
            else:
                _real_consumer(self)._forget_upload(ref)
                # Surface error details (writer exception, size-limit, etc.)
                err_entry = mgr._entries.get(ref)
                error_msg = err_entry.error if err_entry and err_entry.error else None
                msg = build_progress_message(ref, 0, "error")
                if error_msg:
                    msg["error"] = error_msg
                await self.send_json(msg)
                if was_live and before is not None and before.error is not None:
                    await self._run_upload_hook(
                        mgr, _UPLOAD_FAILED, before, upload_failure_reason(before)
                    )

        elif frame["type"] == "complete":
            _real_consumer(self)._forget_upload(ref)
            entry = mgr.complete_upload(ref, owner=owner)
            if entry:
                await self.send_json(build_progress_message(ref, 100, "complete"))
                if was_live:
                    await self._run_upload_hook(mgr, _UPLOAD_FINISHED, entry)
            else:
                err_entry = mgr._entries.get(ref)
                error_msg = err_entry.error if err_entry else "Unknown error"
                await self.send_json(
                    {
                        "type": "upload_progress",
                        "ref": ref,
                        "progress": 0,
                        "status": "error",
                        "error": error_msg,
                    }
                )
                if was_live and before is not None and before.error is not None:
                    await self._run_upload_hook(
                        mgr, _UPLOAD_FAILED, before, upload_failure_reason(before)
                    )

        elif frame["type"] == "cancel":
            _real_consumer(self)._forget_upload(ref)
            mgr.cancel_upload(ref, owner=owner)
            await self.send_json(build_progress_message(ref, 0, "cancelled"))
            if was_live and before is not None and ref not in mgr._entries:
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, before, "cancelled")

    async def _run_upload_hook(self, mgr: Any, hook: str, entry: Any, *extra: Any) -> None:
        """Run the view's upload hook ``hook`` for ``entry`` as a turn (#4312).

        The hooks are optional methods on the view: ``handle_upload_started``,
        ``handle_upload_progress`` (opt-in per slot, ``progress_hook=True``),
        ``handle_upload_finished`` and ``handle_upload_failed``. A view that
        defines none pays nothing: no lock, no turn, no render.

        On a socket that hosts several views (or whose view has turns queued),
        the hook is a turn on the view's lane (#3252): queued after the frame
        that called for it, so it runs in order with the view's other frames
        and a slow hook never holds up the receive loop or another view. Called
        from the lane's own running turn, it runs there, before the frames
        queued behind. A socket with one idle view runs it inline, as an event.
        Either way it waits for the render lock as an event does, then runs as
        a ``push``/``upload`` turn that renders and drains, like a server push.
        """
        view = self.view_instance
        if view is None or getattr(view, "_upload_manager", None) is not mgr:
            return
        # A hook is a method the view's class defines.
        if not callable(getattr(type(view), hook, None)):
            return
        lane = getattr(self, "_lane", None)
        if not (lane is not None and lane.running_here()) and (
            _real_consumer(self)._slot_map() or (lane is not None and lane.busy())
        ):
            if lane is None:
                lane = self._lane = ViewLane()
            # Always accepted (a hook is not refused like a frame): an upload
            # calls at most started, eleven progress steps and one ending.
            lane.submit(self._run_queued_upload_hook, (view, hook, entry, extra), size=0)
            return
        await self._render_lock.acquire()
        await self._run_upload_hook_turn(view, hook, entry, extra)

    @owned_diagnostic_scope
    async def _run_queued_upload_hook(self, item: Tuple[Any, str, Any, Tuple[Any, ...]]) -> None:
        """Run an upload hook queued on the view's lane (#4312)."""
        view, hook, entry, extra = item
        if self.view_instance is not view:
            return  # the view was replaced while the hook waited
        await self._render_lock.acquire()
        await self._run_upload_hook_turn(view, hook, entry, extra)

    @_binds_tenant_of(lambda self, view, *args: view)
    @_consumer_turn("push", "upload", releases_lock=True)
    async def _run_upload_hook_turn(
        self, view: Any, hook: str, entry: Any, extra: Tuple[Any, ...]
    ) -> None:
        """Call one upload hook, render and send. Caller holds the lock (#4312).

        Always releases ``_render_lock``. A hook that raises is logged and
        renders nothing; the upload goes on as if the hook were absent. A
        started, progress or finished hook does not run for an upload the view
        has dropped meanwhile (cancelled or consumed by a turn that held the
        lock).
        """
        from djust._internal.transport.server_turn import UploadWork

        def live(view: Any) -> bool:
            if hook == _UPLOAD_FAILED:
                return True
            mgr = getattr(view, "_upload_manager", None)
            return mgr is not None and mgr._entries.get(entry.ref) is entry

        work = UploadWork(hook, (entry.upload_name, entry, *extra), live)
        try:
            await self._locked_server_turn(view, work)
        except Exception as e:  # noqa: BLE001
            self._log_view_hook_failure(
                view, e, "Error in upload hook %s: %s", hook, e, traceback=True
            )

    #: Seconds before a deadline turn the view's full lane refused is tried again.
    _UPLOAD_DEADLINE_RETRY_S = 1.0

    def _arm_upload_deadline(self, mgr: Any, ref: str, delay: Optional[float] = None) -> None:
        """Start the timer that enforces the upload slot's ``timeout=`` (#4118).

        It fires after ``delay`` seconds (default: the time the upload has
        left, on the monotonic clock the loop's timers use) and runs
        :meth:`_upload_deadline_turn` as a turn of the view: on the view's lane
        when it has one in use, and under the view's render lock either way, so
        it never interleaves with a handler (one iterating
        ``consume_uploaded_entries()``, for example). The manager keeps the
        timer and cancels it when the upload ends or the session closes.
        """
        if delay is None:
            delay = mgr.remaining(ref)
            if delay is None:
                return
        loop = asyncio.get_running_loop()
        item = {"mgr": mgr, "ref": ref}

        def _fire() -> None:
            queued = _real_consumer(self)._queue_on_lane(self, "_upload_deadline_turn", item)
            if queued:
                return
            if queued is None:
                # The view's lane is full: try again shortly, not never.
                self._arm_upload_deadline(mgr, ref, self._UPLOAD_DEADLINE_RETRY_S)
                return
            task = loop.create_task(self._upload_deadline_turn(item))
            _UPLOAD_EXPIRY_TASKS.add(task)
            task.add_done_callback(_UPLOAD_EXPIRY_TASKS.discard)

        mgr.set_deadline_handle(ref, loop.call_later(max(delay, 0.0), _fire))

    async def _upload_deadline_turn(self, item: Dict[str, Any]) -> None:
        """An upload's ``timeout=`` timer fired: expire it, or wait the rest.

        A timer can fire a little early (clock resolution), and the upload can
        have been resumed (its clock restarted) since it was armed: an upload
        with time left gets a new timer for that time instead.
        """
        mgr, ref = item["mgr"], item["ref"]
        lock = getattr(self, "_render_lock", None)
        async with lock if lock is not None else contextlib.nullcontext():
            if getattr(self.view_instance, "_upload_manager", None) is not mgr:
                return  # the view was replaced or its uploads cleaned up
            left = mgr.remaining(ref)
            if left is None:
                return  # finished, failed or cancelled meanwhile
            if left > 0:
                self._arm_upload_deadline(mgr, ref, left)
                return
            # The failed hooks are turns of their own: they take the render
            # lock, so they run once this turn has released it.
            expired = await self._expire_overdue_uploads(mgr, run_hooks=False)
        for entry in expired:
            await self._run_upload_hook(mgr, _UPLOAD_FAILED, entry, "timeout")

    async def _expire_overdue_uploads(self, mgr: Any, run_hooks: bool = True) -> List[Any]:
        """Cancel the uploads of ``mgr`` past their ``timeout=`` and tell the
        browser: an ``upload_progress`` with status ``cancelled`` and the
        reason in ``error`` (#4118).

        Returns the expired entries. With ``run_hooks`` (the default) the
        view's ``handle_upload_failed(name, entry, "timeout")`` runs for each
        (#4312); a caller that holds the render lock passes False and runs
        them after releasing it.
        """
        from djust.uploads import build_progress_message

        if getattr(self.view_instance, "_upload_manager", None) is not mgr:
            return []  # the view was replaced or its uploads cleaned up
        held = dict(mgr._entries)
        expired: List[Any] = []
        for ref, reason in mgr.expire_overdue():
            _real_consumer(self)._forget_upload(ref)
            message = build_progress_message(ref, 0, "cancelled")
            message["error"] = reason
            await self.send_json(message)
            if ref in held:
                expired.append(held[ref])
        if run_hooks:
            for entry in expired:
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, entry, "timeout")
        return expired
