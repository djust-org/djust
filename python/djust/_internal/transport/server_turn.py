"""The one body of every turn the server starts (ADR-044).

A push, a PostgreSQL NOTIFY, a tick and an upload hook differ in the view code
they call and in the tags of the frame they send. Everything around that is the
same, and it is written here once, for the WebSocket and for SSE, with and
without the worker pool:

1. authorize the view against a fresh session, before any of its code runs;
2. run the view's hooks (:class:`ServerWork`);
3. move the session's scoped-push groups if a hook changed ``push_scope``;
4. when nothing asked for a render, store the session writes and send the
   queued effects, with no frame;
5. otherwise commit, render and send one frame;
6. release the events that waited for an activity the turn made visible.

What stays with each caller is what differs between them: how a turn that finds
the view busy waits (a push queues, a tick and a NOTIFY give up), which lock it
holds, and how a frame reaches the browser. A caller is a :class:`ServerTurnPort`.
"""

import logging
from typing import Any, ClassVar, Dict, Generator, List, NamedTuple, Optional, Protocol, Tuple

from djust._internal.state.held_rows import rows_written

logger = logging.getLogger(__name__)


class HookCall(NamedTuple):
    """One call into the view's code."""

    fn: Any
    args: Tuple[Any, ...] = ()
    kwargs: Dict[str, Any] = {}


HookCalls = Generator[HookCall, None, None]


class ServerTurnPort(Protocol):
    """What :func:`run_server_turn` needs from a consumer or a runtime."""

    view_instance: Any

    async def _start_server_turn(self, view: Any, work: "ServerWork") -> bool:
        """Authorize the turn, then run ``work``'s hooks. False when refused
        (the client has been told)."""

    async def _sync_server_turn_groups(self, view: Any) -> None:
        """Match the session's channel-layer groups to the view."""

    async def _send_server_turn(self, view: Any, work: "ServerWork") -> bool:
        """Commit, render and send. False when no frame was sent."""

    async def _release_activity_events(self, view: Any) -> None:
        """Dispatch the events that waited for a now visible activity."""

    async def _flush_all_pending(self, source: str) -> None:
        """Send the queued effects without a render."""


class ServerWork:
    """The view code one server turn runs, and what came of it.

    :meth:`calls` is written once and driven two ways: :meth:`run` makes each
    call from the event loop, :meth:`run_sync` makes them all on the thread the
    caller is already on (the worker pool's one hop). An exception a hook raises
    is raised at the ``yield`` that asked for the call.
    """

    #: Names the turn where its session writes are stored.
    source: ClassVar[str] = "push"
    #: Names the turn on a frame that carries effects only.
    flush_source: ClassVar[str] = "push"
    #: How the turn's render frame is tagged.
    frame: ClassVar[Dict[str, Any]] = {"source": "broadcast", "broadcast": True}

    def __init__(self) -> None:
        #: A hook completed: background work it queued may start.
        self.ran = False
        #: Something asked for a render.
        self.render = False
        self.failures: List[BaseException] = []
        #: The worker pool's render, when the hooks and it ran in one hop.
        self.offloaded: Any = None

    def hooks(self, view: Any) -> List[Any]:
        """The hooks :meth:`calls` may call; only a peek, to choose a thread."""
        raise NotImplementedError

    def calls(self, port: Any, view: Any) -> HookCalls:
        raise NotImplementedError

    def failure_message(self, view: Any, exc: BaseException) -> Tuple[Any, ...]:
        """The log line of a hook that raised."""
        return ("Error in server_push: %s", exc)

    def fits_one_hop(self, view: Any) -> bool:
        """Whether the worker pool can run the whole turn on one thread.

        An ``async def`` hook must run on the loop, and so must an ``async
        def check_permissions``, which is awaited before the hooks (#4152).
        """
        from djust._internal.transport.view_hooks import is_async_hook
        from djust.auth.core import has_async_check_permissions

        return not has_async_check_permissions(view) and not any(
            callable(hook) and is_async_hook(hook) for hook in self.hooks(view)
        )

    async def call(self, view: Any, call: HookCall) -> None:
        from djust._internal.transport.view_hooks import call_hook

        await call_hook(call.fn, *call.args, **call.kwargs)

    async def run(self, port: Any, view: Any) -> None:
        """Run the hooks from the event loop."""
        steps = self.calls(port, view)
        step = next(steps, None)
        while step is not None:
            try:
                await self.call(view, step)
            except Exception as exc:  # noqa: BLE001 - the work decides
                step = _raise_in(steps, exc)
            else:
                step = next(steps, None)

    def run_sync(self, port: Any, view: Any) -> None:
        """Run the hooks on this thread, each in its ``sync_turn_wrapper`` step
        (#3646), as :meth:`run` does."""
        from djust._internal.transport.view_hooks import _hook_step
        from djust.sync_turn import run_sync_step

        steps = self.calls(port, view)
        step = next(steps, None)
        while step is not None:
            try:
                run_sync_step(view, _hook_step(step.fn), step.fn, *step.args, **step.kwargs)
            except Exception as exc:  # noqa: BLE001 - the work decides
                step = _raise_in(steps, exc)
            else:
                step = next(steps, None)


def _raise_in(steps: HookCalls, exc: BaseException) -> Optional[HookCall]:
    """Raise ``exc`` where ``steps`` waits; the next call, or None at the end."""
    try:
        return steps.throw(exc)
    except StopIteration:
        return None


def _wants_render(view: Any) -> bool:
    from djust.websocket import _resolve_skip_render

    return not _resolve_skip_render(view)


class PushWork(ServerWork):
    """Server pushes, in arrival order: a backlog costs one render (#3001)."""

    def __init__(self, events: Any) -> None:
        super().__init__()
        self.events = list(events)
        self.child_renders: List[Tuple[str, Any]] = []

    def hooks(self, view: Any) -> List[Any]:
        names = [event.get("handler") for event in self.events]
        return [getattr(view, name, None) for name in names if isinstance(name, str)]

    def _matching_task_children(self, view: Any, event: Dict[str, Any]) -> List[Tuple[str, Any]]:
        if event.get("handler") != "_on_live_tasks_changed":
            return []
        getter = getattr(view, "_get_all_child_views", None)
        if not callable(getter):
            return []
        children = getter() or {}
        if not isinstance(children, dict):
            return []
        target_group = event.get("group")
        matched: List[Tuple[str, Any]] = []
        for child_id, child in list(children.items()):
            if getattr(type(child), "_djust_live_tasks", False) is not True:
                continue
            if target_group is not None and child._live_task_group() != target_group:
                continue
            matched.append((child_id, child))
        return matched

    def calls(self, port: Any, view: Any) -> HookCalls:
        from djust.push import push_tenant_matches
        from djust.websocket import LiveViewConsumer

        seen_children: set[str] = set()
        for event in self.events:
            # A hook can navigate or close the page: check before each push.
            if port.view_instance is not view:
                return
            try:
                # Checked on arrival too. The turn that held the lock since may
                # have moved the view to another tenant.
                if not push_tenant_matches(view, event):
                    continue
                hook = LiveViewConsumer._prepare_server_push(view, event)
                if hook is not None:
                    yield HookCall(hook[0], kwargs=hook[1])
                    self.ran = True
                    if _wants_render(view):
                        self.render = True
                for child_id, child in self._matching_task_children(view, event):
                    child_hook = getattr(child, "_on_live_tasks_changed", None)
                    if not callable(child_hook):
                        continue
                    yield HookCall(child_hook)
                    self.ran = True
                    if _wants_render(child) and child_id not in seen_children:
                        seen_children.add(child_id)
                        self.child_renders.append((child_id, child))
            except Exception as exc:  # noqa: BLE001 - logged; the next push still runs
                self.failures.append(exc)
                continue
            if hook is None and event.get("handler") != "_on_live_tasks_changed":
                self.ran = True
                if _wants_render(view):
                    self.render = True


class NotifyWork(ServerWork):
    """A PostgreSQL NOTIFY, for the view's ``handle_info``."""

    source = "db_notify"
    flush_source = "notify"

    def __init__(self, message: Dict[str, Any]) -> None:
        super().__init__()
        self.message = message

    def hooks(self, view: Any) -> List[Any]:
        return [getattr(view, "handle_info", None)]

    def calls(self, port: Any, view: Any) -> HookCalls:
        handler = getattr(view, "handle_info", None)
        if callable(handler):
            try:
                yield HookCall(handler, (self.message,))
            except Exception as exc:  # noqa: BLE001 - logged; nothing renders
                self.failures.append(exc)
                return
        self.ran = True
        self.render = _wants_render(view)

    def failure_message(self, view: Any, exc: BaseException) -> Tuple[Any, ...]:
        return ("db_notify: handle_info raised on %s: %s", type(view).__name__, exc)


class TickWork(ServerWork):
    """One ``handle_tick``. A tick that raises raises out of the turn."""

    source = "tick"
    flush_source = "tick"
    frame = {"source": "tick", "event_name": "tick"}

    def hooks(self, view: Any) -> List[Any]:
        return [getattr(view, "handle_tick", None)]

    async def call(self, view: Any, call: HookCall) -> None:
        from djust._internal.transport.view_hooks import call_tick

        await call_tick(view)

    def calls(self, port: Any, view: Any) -> HookCalls:
        from djust.websocket import _snapshot_assigns

        before = _snapshot_assigns(view)
        yield HookCall(view.handle_tick)
        self.ran = True
        if port.view_instance is not view:
            return
        # A tick that set ``_skip_render`` does not pay for the second snapshot
        # (#2822). ``_force_full_html`` (#1981) wins over an unchanged one: an
        # in-place mutation is invisible to it.
        self.render = _wants_render(view) and (
            bool(getattr(view, "_force_full_html", False))
            or before != _snapshot_assigns(view)
            or rows_written(view)
        )


class UploadWork(ServerWork):
    """One upload hook (#4312). ``live`` says whether the upload it is about
    still belongs to the view."""

    source = "upload"

    def __init__(self, hook: str, args: Tuple[Any, ...], live: Any) -> None:
        super().__init__()
        self.hook = hook
        self.args = args
        self.live = live

    def hooks(self, view: Any) -> List[Any]:
        return [getattr(view, self.hook, None)]

    def calls(self, port: Any, view: Any) -> HookCalls:
        handler = getattr(view, self.hook, None)
        if not callable(handler) or not self.live(view):
            return
        try:
            yield HookCall(handler, self.args)
        except Exception as exc:  # noqa: BLE001 - logged; the upload goes on
            self.failures.append(exc)
            return
        self.ran = True
        self.render = _wants_render(view)

    def failure_message(self, view: Any, exc: BaseException) -> Tuple[Any, ...]:
        return ("Upload hook %s raised on %s: %s", self.hook, type(view).__name__, exc)


async def _send_child_renders(port: Any, view: Any, work: ServerWork) -> bool:
    """Render and emit updated HTML frames for sticky/embedded children changed by a push."""
    renders = getattr(work, "child_renders", None)
    if not renders:
        return False
    from asgiref.sync import sync_to_async

    from djust._internal.render.render_frame import render_frame
    from djust.sync_turn import sync_step
    from djust.websocket import render_embedded_child_html

    sent_any = False
    children = getattr(view, "_get_all_child_views", lambda: {})() or {}
    for child_id, child in renders:
        if children.get(child_id) is not child:
            continue
        try:
            html = await sync_to_async(sync_step(child, "render", render_embedded_child_html))(
                child
            )
        except Exception as exc:  # noqa: BLE001 - never break the turn over one child
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (child, view),
                exc,
                "Embedded child %s render after server push failed",
                child_id,
                traceback=True,
            )
            continue
        frame = render_frame(source="broadcast", view_id=child_id, html=html)
        transport = getattr(port, "transport", None)
        if transport is not None and callable(getattr(transport, "send", None)):
            await transport.send(frame)
            sent_any = True
        elif callable(getattr(port, "send_json", None)):
            await port.send_json(frame)
            sent_any = True
    return sent_any


async def run_server_turn(port: ServerTurnPort, view: Any, work: ServerWork) -> bool:
    """Run ``work`` on ``view`` as described above. Whether a frame was sent.

    The caller holds the view's render lock. When it is released, and only if
    ``work.ran``, the caller starts the background work the hooks queued
    (#2955), also when this raised.
    """
    from djust.runtime import store_turn_session_writes

    if view is None or port.view_instance is not view:
        return False
    if not await port._start_server_turn(view, work):
        return False
    for exc in work.failures:
        _log_hook_failure(port, view, work, exc)
    # Every step awaits, and the view can be replaced during each.
    if port.view_instance is not view or not work.ran:
        return False
    await port._sync_server_turn_groups(view)
    if port.view_instance is not view:
        return False
    sent_children = await _send_child_renders(port, view, work)
    if not work.render:
        # No frame of its own (#3034): there is no ``ref`` to acknowledge, and
        # a bare noop would end the loading state of an event in flight. With
        # no commit either, the hooks' session writes are stored here (#4168).
        await store_turn_session_writes(view, work.source)
        await port._flush_all_pending(work.flush_source)
        return sent_children
    if not await port._send_server_turn(view, work):
        return sent_children
    await port._release_activity_events(view)
    return True


def _log_hook_failure(port: Any, view: Any, work: ServerWork, exc: BaseException) -> None:
    from djust._internal.exposure.diagnostics import log_failure_for

    message, *args = work.failure_message(view, exc)
    log_failure_for(logger, (view, port.view_instance), exc, message, *args, traceback=True)
