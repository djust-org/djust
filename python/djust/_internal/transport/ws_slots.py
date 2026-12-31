"""Multi-view slot routing, live_redirect, and HTML recovery for LiveViewConsumer (#4530)."""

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


class _ConsumerSlotsMixin:
    """Multi-view slot routing, live_redirect, and HTML recovery for LiveViewConsumer (#4530)."""

    _recovery_html: Optional[str]
    _recovery_contracts: Optional[bytes]
    _recovery_deferred: Optional[int]
    _recovery_owner: Optional[Any]

    def _slot_map(self) -> Dict[str, "ViewSlot"]:
        """The views mounted beside the page view, keyed by ``target_id``.

        Created on first use: tests build consumers without ``__init__``.
        """
        slots = getattr(self, "_slots", None)
        if slots is None:
            slots = self._slots = {}
        return slots

    def _view_consumers(self) -> List[Any]:
        """The consumer-like of every mounted view, in mount order.

        The consumer itself when the page view is mounted, then the stand-in
        (``SlotConsumer``) of each mounted slot. Code that must act on every
        view of the socket loops over these: each reads and writes its own
        view's state through the same attribute names.
        """
        consumers: List[Any] = []
        if self.view_instance is not None:
            consumers.append(self)
        for slot in list(self._slot_map().values()):
            if slot.facade.view_instance is not None:
                consumers.append(slot.facade)
        return consumers

    def _mounted_views(self) -> List[Any]:
        """Every view mounted on this socket, each once, in mount order."""
        views: List[Any] = []
        for consumer in self._view_consumers():
            view = consumer.view_instance
            if all(view is not v for v in views):
                views.append(view)
        return views

    def _default_consumer(self) -> Any:
        """The view a frame that names no ``target_id`` is for.

        The page view. A socket that only hosts ``mount_batch`` views has none;
        a client that predates ``target_id`` addresses the view it mounted
        last, as it always did.
        """
        if self.view_instance is not None:
            return self
        for slot in reversed(list(self._slot_map().values())):
            if slot.facade.view_instance is not None:
                return slot.facade
        return self

    def _route_consumer(self, data: Dict[str, Any]) -> Optional[Any]:
        """The consumer-like a frame is addressed to, or ``None`` to refuse it.

        A frame names its view with ``target_id``. Naming a view that is not
        mounted (torn down, never mounted, forged) is refused, never answered
        by another view: running an event on the page view because its sibling
        went away would change the wrong view's state.
        """
        if "target_id" not in data or data.get("target_id") is None:
            return self._default_consumer()
        target = data.get("target_id")
        if not valid_target_id(target):
            return None
        slot = self._slot_map().get(target)
        if slot is None or slot.facade.view_instance is None:
            return None
        return slot.facade

    def _consumer_for_view(self, view: Any) -> Optional[Any]:
        """The consumer-like whose mounted view is ``view``."""
        if view is None:
            return None
        for consumer in self._view_consumers():
            if consumer.view_instance is view:
                return consumer
        return None

    def _channel_targets(self, event: Dict[str, Any]) -> List[Any]:
        """The consumer-likes a channel-layer message is for.

        A push, presence event or db_notify reaches the socket once, however
        many of its views joined the group, so the message is routed here. With
        one view mounted it is that view's, as it always was. With several it
        goes to every view that joined the group it was sent to
        (``event["group"]``, stamped by the framework's senders); a message that
        names no group is dropped, because applying a push to the wrong view
        would change the wrong view's state.
        """
        consumers = self._view_consumers()
        if len(consumers) <= 1:
            return consumers
        group = event.get("group")
        if isinstance(group, str) and group:
            from djust.runtime import view_groups_of

            return [c for c in consumers if group in view_groups_of(c)]
        logger.debug(
            "[djust] channel message without a group dropped: %d views mounted", len(consumers)
        )
        return []

    async def _untrack_presence_of(self, views: List[Any]) -> None:
        """Untrack the presence of every view being torn down (#3250 review M3)."""
        from djust._internal.transport.child_lifecycle import untrack_view_presence

        for view in views:
            if hasattr(view, "untrack_presence"):
                await sync_to_async(untrack_view_presence)(view)

    @staticmethod
    def _forget_observed_view(consumer: Any) -> None:
        """Drop one view's observability registry entry (it is weakly held
        anyway, but explicit cleanup avoids a brief stale entry window)."""
        session_id = getattr(consumer, "session_id", None)
        if session_id:
            try:
                from djust.observability.registry import unregister_view

                unregister_view(session_id)
            except Exception:  # noqa: BLE001
                pass  # Observability never blocks shutdown.

    def _defer_presence_untrack(self, views: List[Any]) -> None:
        """Hold the presence of views a mount frame replaces until it has mounted (#3254).

        Presence is one record per mounted view, so the replacement joins the
        room as a second connection of the user while the old view's is still
        there: the user is never absent between the two, and same-room
        navigation neither fires a leave nor drops the peers' count. The rest
        of the old view's teardown (groups, tick, waiters, uploads) is not
        deferred. ``receive`` untracks these when the frame is done, and the
        disconnect does if the socket dies first.
        """
        pending = getattr(self, "_deferred_presence_untrack", None) or []
        pending.extend(v for v in views if getattr(v, "_presence_tracked", False))
        self._deferred_presence_untrack = pending

    async def _flush_deferred_presence_untrack(self) -> None:
        """Untrack the deferred views one by one (#3254).

        A view leaves the queue only once it is untracked, so a cancellation
        partway through puts the rest (and the view in flight, whose untrack is
        idempotent) back for the disconnect to take instead of dropping them.
        """
        pending = self._take_deferred_presence_untrack()
        try:
            while pending:
                await self._untrack_presence_of([pending[0]])
                pending.pop(0)
        finally:
            if pending:
                self._deferred_presence_untrack = [
                    *pending,
                    *(getattr(self, "_deferred_presence_untrack", None) or []),
                ]

    def _take_deferred_presence_untrack(self) -> List[Any]:
        """The views whose presence is waiting to be untracked, forgotten here (#3254)."""
        pending = getattr(self, "_deferred_presence_untrack", None) or []
        self._deferred_presence_untrack = []
        return pending

    async def _discard_group(self, group: str) -> None:
        """Leave one group while the socket closes. A channel-layer error is logged:
        the rest of the teardown, the views' ``disconnected()`` included, must run."""
        try:
            await self.channel_layer.group_discard(group, self.channel_name)
        except Exception:  # noqa: BLE001 - leaving is best effort
            logger.warning("Error leaving channel group %s", group)

    async def _leave_view_groups(self, consumer: Any) -> None:
        """Leave every channel-layer group one view of the socket joined (disconnect).

        Its server-push view group, its presence groups, its scoped-push and
        presence-scope groups and its ``db_notify`` groups. ``consumer`` is the
        consumer itself (the page view) or a slot's stand-in.
        """
        # Leave per-view channel group
        if consumer._view_group:
            await self._discard_group(consumer._view_group)

        # Leave every presence group the mounts joined (#3202)
        from djust.presence import leave_presence_groups

        await leave_presence_groups(consumer)

        # Leave the scoped server-push groups of the view's push_scope (#3004)
        from djust.push import leave_push_scope_groups

        await leave_push_scope_groups(consumer)

        # Leave the tab's state flush groups (#4164 item 1).
        for group in list(getattr(consumer, "_djust_state_flush_groups", None) or ()):
            try:
                await self.channel_layer.group_discard(group, self.channel_name)
            except Exception:  # noqa: BLE001
                logger.warning("Error leaving a state flush group")
        if getattr(consumer, "_djust_state_flush_groups", None):
            consumer._djust_state_flush_groups = set()

        # Leave db_notify groups registered by NotificationMixin.listen()
        db_notify_channels = getattr(consumer, "_db_notify_channels", None)
        if db_notify_channels:
            for ch in list(db_notify_channels):
                try:
                    await self.channel_layer.group_discard(
                        f"djust_db_notify_{ch}", self.channel_name
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning("Error leaving db_notify group for %s: %s", ch, e)

    async def _release_before_mount(self) -> None:
        """Make room for a page ``mount`` (one with no ``target_id``) (#3245).

        A page mount replaces the views mounted on the socket, as
        ``live_redirect`` does: they are torn down first. A view mounted with a
        ``target_id`` is added beside the others instead (``_mount_slot``).
        """
        if self._view_consumers():
            await self._release_mounted_views(reason="view_replaced")

    async def _release_consumer_view(
        self,
        consumer: Any,
        *,
        reason: str,
        navigation: bool,
        keep: Optional[Dict[str, Any]] = None,
        defer_presence: bool = False,
    ) -> None:
        """Tear down the view one consumer-like runs (the page view or a slot).

        Leaves the channel groups the view joined (view, presence,
        presence-scope, db_notify, scoped push), untracks its presence, stops
        its tick task, drops the pushes deferred for it (#3001), and releases
        the view (``release_root_view``: waiters, embedded children, uploads,
        live handles; #3244). ``keep`` holds the sticky children a
        ``live_redirect`` preserves: they are removed from the view's registry
        first, so they survive with their waiters and background work.

        With ``defer_presence`` (a view a mount replaces), its presence is
        untracked after the replacement mounts, not here (#3254;
        ``_defer_presence_untrack``). A view that goes with nothing replacing it
        (an unmount, a refusal) is untracked at once.
        """
        from djust._internal.transport.child_lifecycle import (
            arelease_root_view,
            fire_view_disconnected,
        )
        from djust.presence import PresenceManager
        from djust.runtime import leave_consumer_view_groups

        view = consumer.view_instance
        # Turns queued for this view run before it goes (#3252).
        lane = getattr(consumer, "_lane", None)
        if lane is not None:
            await lane.quiesce()
        # What its last turns changed is saved before it goes (a deferred save,
        # ``_save_policy``): Back to it restores that from the store.
        await _flush_states_of([consumer], reason="navigation")
        self._forget_uploads_of(consumer)
        await leave_consumer_view_groups(consumer)
        # Presence waits for the replacement mount (#3254): see
        # ``_defer_presence_untrack``. Not for a backend with one record per
        # user (the old contract): there the replacement's join and this
        # view's leave address the same record, so the order stays leave, mount.
        if view is not None and getattr(view, "_presence_tracked", False):
            if defer_presence and await sync_to_async(PresenceManager.per_connection)():
                self._defer_presence_untrack([view])
            else:
                await self._untrack_presence_of([view])

        task = consumer._tick_task
        if task:
            # A view refused during its own tick ends that tick's task here:
            # cancelling the task that is running this would cancel the rest
            # of the teardown. The loop stops on its own, the view being gone.
            if task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass  # Expected when cancelling a running tick task
            consumer._tick_task = None

        # Pushes deferred for the old view must not reach the new one (#3001).
        if view is not None:
            consumer._cancel_own_deferred_pushes()

        if view is not None:
            # Drop the kept sticky children from the old view's registry first,
            # WITHOUT ``_unregister_child`` (which would tear them down): they
            # survive this navigation and keep running on their stash refs.
            # A child may be registered under its auto-generated view_id OR
            # under its sticky_id, so it is found by identity.
            registry = getattr(view, "_child_views", None)
            if keep and type(registry) is dict:
                for sticky_child in keep.values():
                    for vid, c in list(registry.items()):
                        if c is sticky_child:
                            registry.pop(vid, None)
                            break
            # The view's ``disconnected()`` hook (#3007): its live mount ends
            # here whether the socket closes or the view is replaced.
            try:
                await fire_view_disconnected(view)
            finally:
                await arelease_root_view(view, navigation=navigation, reason=reason)

        consumer.view_instance = None
        # (#1919, Finding A) Null the shared runtime's view too BEFORE the
        # re-mount. ``_mount_page`` also nulls it, but doing it
        # here keeps the teardown self-consistent: a re-mount on this connection
        # must never be no-op'd by ``dispatch_mount``'s idempotency early-return —
        # this is the live_redirect re-mount landmine the Finding-A net guards.
        runtime = getattr(consumer, "_runtime", None)
        if runtime is not None:
            runtime.view_instance = None

    async def _release_mounted_views(
        self, *, reason: str, keep: Optional[Dict[str, Any]] = None
    ) -> None:
        """Tear down every view mounted on this socket before it is replaced.

        The teardown ``live_redirect`` always did, shared with a page ``mount``
        frame (#3245): the page view and every slot go, each as
        :meth:`_release_consumer_view` describes. ``keep`` is the page view's
        preserved sticky children.
        """
        slots = list(self._slot_map().values())
        self._slot_map().clear()
        await self._release_consumer_view(
            self, reason=reason, navigation=True, keep=keep, defer_presence=True
        )
        for slot in slots:
            slot.closing = True
            await self._release_consumer_view(
                slot.facade, reason=reason, navigation=True, defer_presence=True
            )
        self._cancel_deferred_pushes()

    async def _release_slot(
        self, slot: "ViewSlot", *, reason: str, navigation: bool = False
    ) -> None:
        """Tear down one slot's view and leave the others live."""
        if self._slot_map().get(slot.target_id) is slot:
            del self._slot_map()[slot.target_id]
        slot.closing = True
        self._forget_observed_view(slot.facade)
        await self._release_consumer_view(
            slot.facade, reason=reason, navigation=navigation, defer_presence=navigation
        )

    async def handle_live_redirect_mount(self, data: Dict[str, Any]) -> None:
        """
        Handle mounting a new view via live_redirect (no WS reconnect).

        The client sends this after receiving a live_redirect navigation command.
        We unmount the current view and mount the new one on the same connection.

        Sticky LiveViews (Phase B):

        * Before teardown, stage the old view's sticky children via
          :meth:`LiveView._preserve_sticky_children`, passing a
          reconstructed request for the new URL so auth is re-checked
          against the new posture. Survivors are stashed on
          ``self._sticky_preserved`` — they hold strong references to
          the sticky ``LiveView`` instances so the normal old-view
          cleanup doesn't GC them.
        * After the new view mounts + renders, scan the rendered HTML
          for ``[dj-sticky-slot="<id>"]`` markers. For each match, call
          ``new_parent._register_child(id, child)`` to transplant the
          preserved instance onto the new parent. Unmatched survivors
          get ``_on_sticky_unmount()`` called and are discarded.
        * Emit a ``sticky_hold`` frame BEFORE the ``mount`` frame listing
          the final survivor ids, so the client reconciles its
          stickyStash against an authoritative list.
        """
        # Reset auto-reattach tracker (ADR-014): a redirect mount starts
        # a fresh template render; any IDs the tag claims should be tracked
        # against this navigation only.
        from djust._internal.transport.child_lifecycle import discard_sticky_child

        self._sticky_auto_reattached = set()
        # Reuse _mount_page — it already handles everything
        # But first, stage the old view's sticky children (Phase B).
        old_view = self.view_instance
        sticky_preserved: Dict[str, Any] = {}
        if old_view is not None and hasattr(old_view, "_preserve_sticky_children"):
            try:
                new_request = self._build_live_redirect_request(data)
                if new_request is None:
                    # URL resolution failed — treat as "auth cannot be
                    # re-checked" and drop every staged sticky by calling
                    # their unmount hooks. Better to unmount than to
                    # retain a sticky whose auth posture we can't
                    # validate against the new URL.
                    for _vid, child in list(
                        old_view._get_all_child_views().items()
                        if hasattr(old_view, "_get_all_child_views")
                        else []
                    ):
                        if getattr(child, "sticky", False) is True:
                            discard_sticky_child(child)
                    sticky_preserved = {}
                else:
                    # #3212: re-check as the user the explicit mount will run as.
                    await self._rederive_live_redirect_user(new_request, data)
                    # #2998: sticky children are re-stamped with this request;
                    # bind the browser's CSRF cookie, as _build_request does.
                    from djust.security.csrf import abind_csrf_cookie

                    await abind_csrf_cookie(new_request, getattr(self, "scope", None))
                    sticky_preserved = await sync_to_async(old_view._preserve_sticky_children)(
                        new_request
                    )
            except Exception:  # noqa: BLE001 — defensive: never break redirect
                logger.exception("sticky children staging failed; proceeding without preservation")
                sticky_preserved = {}
        # Stash on the consumer for post-mount reattachment.
        self._sticky_preserved = sticky_preserved

        # Tear the old view down: its groups, tick and deferred pushes, and
        # the view itself with every child that is not kept sticky (#3244).
        await self._release_mounted_views(reason="view_navigation", keep=sticky_preserved)

        # Parse state_snapshot if the client sent one so it can be forwarded
        # to _mount_page for back-nav state restoration. The mount restores
        # it only for an explicit view's ``persist="client"`` fields, after
        # verifying the token.
        state_snapshot = data.get("state_snapshot")
        if state_snapshot is not None and not isinstance(state_snapshot, dict):
            # Malformed payload — ignore and proceed with fresh mount.
            logger.warning("state_snapshot payload is not a dict for live_redirect_mount; ignoring")
            state_snapshot = None

        # Now mount the new view using the standard mount flow. We pass
        # ``sticky_preserved`` so ``_mount_page`` can emit the
        # ``sticky_hold`` frame BEFORE its ``mount`` frame — ordering
        # is load-bearing (see Fix #1 / issue tag). ``_mount_page``
        # mutates ``self._sticky_preserved`` to the final survivor set
        # after the slot scan; if it raises mid-flight we drain any
        # staged children so their background tasks don't leak.
        #
        # #1647: trust the DESTINATION URL over the client-supplied `view`.
        # The client's resolveViewPath() falls back to the current container's
        # dj-view (the SOURCE view) when its route map is empty — which is the
        # default for apps using plain Django path() URLconfs (no
        # live_session()). Mounting the source class against the new URL's
        # request raises. Resolve the target view server-side from the URL; only
        # override when it maps to a djust LiveView, so the live_session
        # route-map path (client resolved correctly) is unaffected.
        #
        # NOT for back-navigation: a `state_snapshot` carries the authoritative
        # `view_slug` for the restored view, and its `url` may be generic (e.g.
        # "/") and resolve to an unrelated view. Skip the URL-override whenever a
        # snapshot is present so back-nav restores the snapshot's view, not
        # whatever the URL happens to map to.
        resolved_view = self._live_redirect_url_view(data)
        if resolved_view and resolved_view != data.get("view"):
            logger.debug(
                "live_redirect_mount: server-resolved target view %s from URL %s (client sent %s)",
                resolved_view,
                sanitize_for_log(data.get("url", "")),
                sanitize_for_log(str(data.get("view"))),
            )
            data = {**data, "view": resolved_view}
        # #3036: ask the runtime to record the destination's document <title>.
        self._live_redirect_mounting = True
        try:
            try:
                await self._mount_page(
                    data,
                    sticky_preserved=sticky_preserved,
                    state_snapshot=state_snapshot,
                )
            finally:
                self._live_redirect_mounting = False
            if self.view_instance is None and self._sticky_preserved:
                # The destination did not mount (refused, or its render
                # failed and was answered with an error frame): no page owns
                # the staged children, so no later mount may pick them up.
                for child in list(self._sticky_preserved.values()):
                    discard_sticky_child(child)
                self._sticky_preserved = {}
            self._queue_destination_title(
                getattr(getattr(self, "_runtime", None), "mount_document_title", None)
            )
            # Anything the new view's ``mount()`` queued for the client has to
            # go out here. On an HTTP load the document carries the title and
            # meta tags, so nothing queued at mount ever needed sending; a
            # redirect mount has no document render, so without this flush a
            # view that sets ``self.page_title`` in ``mount()`` leaves the tab
            # showing the page the reader navigated away from.
            await self._flush_all_pending("mount")
        except Exception:
            # Drain any staged stickys so their async tasks / groups
            # clean up. Without this, a render/auth failure on the NEW
            # view would leave preserved sticky instances alive on the
            # consumer with background work still running on a
            # "zombie" instance whose parent is gone.
            for child in list(self._sticky_preserved.values()):
                discard_sticky_child(child)
            self._sticky_preserved = {}
            raise

    def _queue_destination_title(self, title: Optional[str]) -> None:
        """Queue the destination page's ``<title>`` after a live redirect (#3036).

        Live navigation swaps only the ``dj-root``, so the tab kept the
        previous page's title unless the new view set ``page_title``. When the
        view queued no title of its own, queue the one its rendered document
        carries (``{% block title %}``) as an ordinary ``page_metadata`` title
        command; ``_flush_all_pending`` sends it. A view's own ``page_title``
        always wins.
        """
        from djust.runtime import _queued_title

        view = self.view_instance
        if not title or view is None or _queued_title(view):
            return
        enqueue = getattr(view, "_enqueue", None)
        if callable(enqueue):
            enqueue("page_metadata", {"action": "title", "value": title})

    def _resolve_view_path_from_url(self, url: str) -> Optional[str]:
        """Resolve a ``live_redirect`` destination URL to its djust LiveView
        dotted path, server-side, via Django's URL resolver (#1647).

        Returns the ``module.QualName`` of the view class wired to ``url`` in the
        URLconf when (and only when) it is a :class:`djust.LiveView` subclass.
        Returns ``None`` when the URL doesn't resolve, or maps to a non-LiveView
        (e.g. a plain Django view) — the caller then keeps the client-supplied
        ``view`` (preserving the ``live_session`` route-map path, where the
        client already resolved the target correctly).
        """
        if not url:
            return None
        from urllib.parse import unquote

        from django.urls import Resolver404, resolve

        from djust.live_view import LiveView

        try:
            # Decoded, like the other two `resolve()` call sites that take a
            # client-supplied URL — see `_resolve_url_kwargs` (runtime.py).
            match = resolve(unquote(url))
        except Resolver404:
            return None
        except Exception:  # noqa: BLE001 — never let URL resolution break mount
            logger.debug("live_redirect view resolution raised for %s", sanitize_for_log(url))
            return None
        # View.as_view() stamps the class onto the returned callable.
        view_class = getattr(match.func, "view_class", None)
        if not (isinstance(view_class, type) and issubclass(view_class, LiveView)):
            return None
        return f"{view_class.__module__}.{view_class.__qualname__}"

    def _build_live_redirect_request(self, data: Dict[str, Any]) -> Any:
        """Reconstruct a minimal Django request for the live_redirect target.

        Used to re-check sticky children's auth against the destination
        URL. Mirrors the request-construction block inside
        :meth:`_mount_page` — session + user come from the WS scope,
        path from the client message. Kept as a distinct helper so the
        sticky staging step can run BEFORE _mount_page destroys the
        old view.

        Returns ``None`` when the destination URL fails to resolve (no
        matching URL pattern) — sticky views whose ``check_permissions``
        relies on ``request.resolver_match.kwargs`` would otherwise
        ``AttributeError`` or silently pass using stale data from the
        old request. The caller treats a ``None`` return as "staging
        impossible, unmount all staged stickys".
        """
        from urllib.parse import unquote

        from django.test import RequestFactory
        from django.urls import resolve, Resolver404

        factory = RequestFactory()
        # The client-supplied URL is attacker-controlled — validate it against
        # path traversal / CRLF / absolute-URL injection before it reaches
        # RequestFactory.get(), resolve(), and the log statements below (#1819).
        page_url = _validate_mount_url(data.get("url", "/"))
        request = factory.get(page_url)
        # Session — same source as _mount_page.
        from djust.utils import build_session_for_request, presented_session_key

        # The presented key, as the runtime's twin reads it (#4102).
        session_key = presented_session_key(getattr(self, "scope", None))
        # Honours settings.SESSION_ENGINE (#2210) — see the note at the twin
        # site in runtime.py. Both go through one helper so they cannot drift.
        session = build_session_for_request(session_key)
        if session is not None:
            request.session = session
        # User — Channels scope user is a LazyObject; assign directly.
        if hasattr(self, "scope") and "user" in self.scope:
            request.user = self.scope["user"]
        # Resolve the destination URL so ``request.resolver_match`` is
        # populated. Sticky views using ``check_permissions(request)``
        # may reference ``request.resolver_match.kwargs`` (e.g.
        # permissions keyed by the PK from the NEW URL). Without this,
        # they'd either ``AttributeError`` or read stale data from the
        # old request.
        try:
            # `unquote` for the same reason as `_resolve_url_kwargs`
            # (runtime.py): `resolve` expects an already-decoded path, and this
            # one is a browser-supplied URL. An encoded segment would hand
            # `check_permissions` a mangled kwarg — and these kwargs are what a
            # sticky view's object-level check reads, so the failure mode is an
            # authorization decision made against the wrong identifier.
            request.resolver_match = resolve(unquote(page_url))
        except Resolver404:
            logger.warning(
                "resolve() failed for live_redirect URL %s; sticky auth cannot be re-checked",
                sanitize_for_log(page_url),
            )
            return None
        return request

    def _live_redirect_url_view(self, data: Dict[str, Any]) -> Optional[str]:
        """The view path the URL overrides the client's ``view`` with, if any.

        The single rule both the mount and the sticky re-check use (#3229):
        no override when a ``state_snapshot`` is present (back-navigation
        restores the snapshot's view), otherwise the LiveView the URL maps to.
        """
        if data.get("state_snapshot"):
            return None
        return self._resolve_view_path_from_url(data.get("url", ""))

    async def _rederive_live_redirect_user(self, request: Any, data: Dict[str, Any]) -> None:
        """Give the sticky re-check the user the new mount will run as (#3212).

        ``_build_live_redirect_request`` takes the connect-time
        ``scope["user"]``. A mount whose session has vanished runs as
        anonymous under a replacement session instead
        (``establish_mount_session``, #3201), so the re-check does the same,
        through the same helper and the runtime's replacement map: the
        redirect's mount then reuses that replacement rather than creating
        another. A live session keeps its user. Every view the redirect can
        mount is explicit, so this does not depend on the target class
        (``data``, the redirect frame, is not read).
        """
        from djust._internal.exposure.auth import establish_mount_session

        runtime = getattr(self, "_runtime", None)
        if request is None or runtime is None:
            return
        presented = getattr(getattr(request, "session", None), "session_key", None)
        replacement = await sync_to_async(establish_mount_session)(
            request, runtime._replacement_sessions.get(presented or ""), ephemeral=True
        )
        if replacement and presented:
            runtime._replacement_sessions[presented] = replacement

    async def handle_presence_heartbeat(self, data: Dict[str, Any]) -> None:
        """Refresh presence on a client ``ping`` (the ping is the heartbeat).

        Refreshes the presence connection of every view mounted on the socket,
        or of the one view the frame names with ``target_id`` (#3254, #3252):
        each is its own connection with its own timeout, so a view mounted
        beside the page view is kept alive too.
        """
        if data.get("target_id") is not None:
            consumer = self._route_consumer(data)
            views = [consumer.view_instance] if consumer is not None else []
        else:
            views = self._mounted_views()
        from djust.sync_turn import sync_step

        for view in views:
            if not hasattr(view, "update_presence_heartbeat"):
                continue
            try:
                await sync_to_async(sync_step(view, "hook", view.update_presence_heartbeat))()
            except Exception as e:
                self._log_view_hook_failure(view, e, "Error updating presence heartbeat: %s", e)

    def _log_view_hook_failure(
        self,
        view: Any,
        exc: BaseException,
        msg: str,
        *args: Any,
        level: str = "error",
        traceback: bool = False,
    ) -> None:
        """Log a failed application hook, value-free unless details are allowed (ADR-038).

        Consumer hooks run outside a runtime turn, so no diagnostic scope is
        open. This opens one, restricts it to the view the hook ran on and to
        the current owner — either restricts, neither grants — and logs through
        :func:`log_failure`, which keeps the call site's message, level and
        traceback wherever details are allowed.
        """
        from djust._internal.exposure.diagnostics import log_failure_for

        log_failure_for(
            logger, (view, self.view_instance), exc, msg, *args, level=level, traceback=traceback
        )

    def _has_live_sticky_children(self) -> bool:
        """True if the parent view currently holds at least one registered
        sticky child (a ``{% live_render sticky=True %}`` embed).

        Used by :meth:`handle_request_html` to decide whether the cached
        ``_recovery_html`` is trustworthy. The cached snapshot is taken on the
        last PARENT render-send (mount / parent event); embedded-child events
        deliberately do NOT re-arm it (they send a scoped ``embedded_update``,
        not a full parent render). So after a child interaction the cached HTML
        holds an OLD child state — replaying it would reset the sticky child to
        that stale state (#1813). For pages WITH live sticky children we
        re-render the parent FRESH at recovery time instead; the (b1)
        live-instance-reuse hatch in ``live_tags.py`` makes that re-render
        faithful to the child's current state.
        """
        view = self.view_instance
        if view is None:
            return False
        get_all = getattr(view, "_get_all_child_views", None)
        if not callable(get_all):
            return False
        try:
            children = get_all()
        except Exception:  # noqa: BLE001 — defensive: never break recovery
            return False
        return any(getattr(child, "sticky_id", None) for child in children.values())

    async def handle_request_html(self, data: Dict[str, Any]) -> None:
        """Serialize recovery with other renders and reject a replaced owner.

        A ``render``/``recovery`` turn (ADR-044): it can re-render the view.
        """
        await self._request_html_turn(self.view_instance, data)

    @_consumer_turn("render", "recovery", locked=False)
    async def _request_html_turn(self, view: Any, data: Dict[str, Any]) -> None:
        async with self._render_lock:
            owner = getattr(self, "_recovery_owner", None)
            if self.view_instance is not view or (owner is not None and owner() is not view):
                await self.send_error("Recovery owner changed. Reload the page.", recoverable=False)
                return
            # A recovery render re-renders the view: authorized every turn.
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                with _tenant_context(getattr(view, "_tenant", None)):
                    await self._handle_request_html_locked(data)
            finally:
                self._end_explicit_turn(view)

    async def _handle_request_html_locked(self, data: Dict[str, Any]) -> None:
        """
        Handle client request for full HTML when VDOM patches fail.

        The client sends {"type": "request_html"} when applyPatches() returns
        false (e.g., due to {% if %} blocks shifting DOM structure). Server
        responds with the last rendered HTML for client-side DOM morphing.

        #1813 (b2)(ii): when the parent has live sticky children, the cached
        ``_recovery_html`` may be stale (it is NOT re-armed on embedded-child
        events, which send scoped ``embedded_update`` frames rather than a full
        parent render). Replaying it would reset the sticky child to mount /
        pre-interaction state — the data-loss bug. For such pages we re-render
        the parent FRESH here; the (b1) live-instance-reuse hatch in
        ``live_tags.py`` makes the fresh render faithful to the live child's
        current state. Recovery is rare and child events frequent, so paying
        the re-render cost on recovery (not on every child event) is also the
        lowest-overhead choice. Non-sticky pages keep the cached-replay path
        unchanged.
        """
        if not self.view_instance:
            await self.send_error("View not mounted")
            return
        # Non-None handle for the nested render closure below (mypy doesn't carry
        # the guard's narrowing into the closure; the view is mounted here).
        view = self.view_instance

        # The html_recovery frame carries the CONSUMER version of the frame it
        # replaces (#1788): the client sets ``clientVdomVersion = data.version``
        # directly on html_recovery (``static/djust/src/03-websocket.js:727``),
        # so it MUST equal ``_recovery_version`` (captured by _arm_recovery from
        # _last_sent_version). The fresh re-render below produces a NEW Rust
        # version which is DISCARDED for the wire — sending it would desync the
        # client against the consumer counter.
        version = getattr(self, "_recovery_version", 0)
        packed = getattr(self, "_recovery_contracts", None)
        contracts: Optional[str] = (
            zlib.decompress(packed).decode("utf-8") if packed is not None else None
        )
        runtime = getattr(self, "_runtime", None)

        def contract_snapshot() -> Optional[str]:
            from djust._internal.transport.parameter_metadata import parameter_contract_manifest

            manifest = parameter_contract_manifest(view)
            if manifest is not None or getattr(runtime, "_parameter_contracts_active", False):
                path = getattr(runtime, "_parameter_contract_view", None)
                if not isinstance(path, str) or not path:
                    raise ValueError("Recovery contract owner unavailable")
                return json.dumps(
                    {"parameter_contracts": manifest, "parameter_contract_view": path}
                )
            return None

        if self._has_live_sticky_children():
            # Re-render the parent fresh so the recovery HTML reflects the live
            # sticky child's CURRENT state (#1813). Mirrors the sync/render
            # sequence used by the async-result path (sync state to Rust, then
            # render_with_diff for the full raw HTML). The fresh Rust version is
            # DISCARDED (#1788) — only the HTML is taken; ``version`` stays the
            # consumer-owned ``_recovery_version``.
            def _sync_and_diff() -> Any:
                if hasattr(view, "_sync_state_to_rust"):
                    view._sync_state_to_rust()
                return view.render_with_diff()

            def _sync_and_render() -> Any:
                from djust.sync_turn import run_sync_step

                # One render step for the pair (#4276): the two methods' own
                # render steps nest in it.
                fresh_html, _patches, _fresh_version = run_sync_step(view, "render", _sync_and_diff)
                return fresh_html, contract_snapshot()

            try:
                render_task = asyncio.create_task(sync_to_async(_sync_and_render)())
                try:
                    html, contracts = await asyncio.shield(render_task)
                except asyncio.CancelledError:
                    # Cancelling sync_to_async cannot stop its worker thread.
                    # Keep the render lock until that worker has settled, but
                    # never send its result after cancellation.
                    while not render_task.done():
                        try:
                            await asyncio.shield(render_task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not render_task.cancelled():
                        render_task.exception()
                    raise
            except Exception:  # noqa: BLE001 — fall back to cached snapshot
                logger.warning(
                    "[djust] request_html fresh re-render failed; falling back "
                    "to cached recovery HTML"
                )
                html = getattr(self, "_recovery_html", None)
        else:
            html = getattr(self, "_recovery_html", None)
            deferred = getattr(self, "_recovery_deferred", None)
            if not html and deferred is not None:
                html = await self._deferred_recovery_html(view, deferred)

        if not html:
            await self.send_error(
                "Recovery HTML unavailable — the server may have restarted. "
                "A page reload will fix this.",
                recoverable=False,
            )
            return

        if contracts is None:
            # Discovery here only decides whether recovery is safe. A current
            # declaration must NEVER be attached to older cached HTML.
            try:
                missing_contracts = await sync_to_async(contract_snapshot)() is not None
            except Exception:
                missing_contracts = True
            if missing_contracts:
                await self.send_error(
                    "Recovery parameter contracts unavailable. Reload the page.",
                    recoverable=False,
                )
                return

        html = await sync_to_async(self.view_instance._strip_comments_and_whitespace)(html)
        html_content = await sync_to_async(self.view_instance._extract_liveview_content)(html)

        if contracts is not None and runtime is not None:
            # Recovery can be the first frame advertising a newly strict owner.
            # Subsequent legacy renders must explicitly clear that snapshot.
            runtime._parameter_contracts_active = True

        # Clear recovery state (one-time use)
        self._recovery_html = None
        self._recovery_deferred = None
        self._recovery_contracts = None
        self._recovery_owner = None

        await self.send_json(
            {
                "type": "html_recovery",
                "html": html_content,
                "version": version,
                **(json.loads(contracts) if contracts is not None else {}),
            }
        )

    async def _deferred_recovery_html(self, view: Any, version: int) -> Optional[str]:
        """The page an event turn left unserialized (``_deferred_html``): the
        tree committed at Rust ``version``, or, when a later render that armed
        nothing (a scoped child update) moved the view on, a fresh render of
        the view as it is now. ``None`` when neither can be had."""

        from djust.sync_turn import sync_step

        def serialize() -> Optional[str]:
            found = view._rust_view.committed_html(version)
            if found is not None:
                return str(found)
            if hasattr(view, "_sync_state_to_rust"):
                view._sync_state_to_rust()
            fresh_html, _patches, _version = view.render_with_diff()
            return fresh_html or None

        try:
            return await sync_to_async(sync_step(view, "render", serialize))()
        except Exception:  # noqa: BLE001 — the caller answers "unavailable"
            logger.warning("[djust] request_html could not serialize the deferred page")
            return None
