"""
AsyncWorkMixin — Background work with immediate UI feedback for LiveView.

Allows event handlers to flush state to the client, then run slow work
in a background thread. When the work completes, the view re-renders
and sends updated patches to the client.

    class MyView(LiveView):
        @event_handler
        def generate_spec(self, **kwargs):
            self.generating = True  # spinner shows immediately
            self.start_async(self._do_generate, name="spec_gen")

        def _do_generate(self):
            self.result = call_slow_api()  # runs in background
            self.generating = False
            # view auto-re-renders when this returns

        def handle_async_result(self, name: str, result=None, error=None):
            '''Optional callback for handling async completion or errors.'''
            if error:
                self.error = str(error)
"""

import asyncio
import inspect
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import (
    Any,
    Callable,
    Coroutine,
    Dict,
    Iterator,
    List,
    Optional,
    Set,
    Tuple,
    TypeVar,
)

from asgiref.sync import iscoroutinefunction, sync_to_async

from .._removed_settings import removed_instance_attribute
from djust._internal.transport.surviving_work import (
    SURVIVING_OWNER,
    ViewDisposedError as ViewDisposedError,  # re-exported (#4182)
    is_surviving,
    mark_surviving,
    refuse_if_disposed,
)

logger = logging.getLogger(__name__)

#: Running ``survive_disconnect=True`` tasks (#4182). asyncio keeps only weak
#: references to tasks, and a survivor is not in its view's
#: ``_async_task_handles`` (so disposal does not cancel it); this set keeps it
#: alive until it finishes. It holds only running tasks and empties itself.
_SURVIVING_TASKS: Set["asyncio.Future[Any]"] = set()

_TaskT = TypeVar("_TaskT", bound="asyncio.Future[Any]")


def cancel_on_owner_loop(future: asyncio.Future[Any]) -> None:
    """Request cancellation safely from render threads or the owning loop."""
    if future.done():
        return
    loop = future.get_loop()
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if loop.is_running() and loop is not current_loop:
        loop.call_soon_threadsafe(future.cancel)
    else:
        future.cancel()


def track_async_task(
    view: Any, task: asyncio.Future[Any], callback: Optional[Callable[..., Any]] = None
) -> None:
    """Keep framework-dispatched work owned by its view until completion.

    A ``survive_disconnect=True`` callback (#4182) is kept alive in a module
    set instead, so the view's disposal does not cancel it. One tracked on an
    already-disposed view never started, and is cancelled like any other.
    """
    if is_surviving(callback) and not getattr(view, "_djust_child_disposed", False):
        _SURVIVING_TASKS.add(task)
        task.add_done_callback(_SURVIVING_TASKS.discard)
        return
    handles = getattr(view, "_async_task_handles", None)
    if handles is None:
        handles = view._async_task_handles = set()
    handles.add(task)
    task.add_done_callback(handles.discard)
    if getattr(view, "_djust_child_disposed", False):
        cancel_on_owner_loop(task)


async def run_async_callback(
    callback: Callable[..., Any],
    args: Any = (),
    kwargs: Optional[Dict[str, Any]] = None,
    *,
    owner: Any = None,
) -> Any:
    """Run one ``start_async`` / ``@background`` callback across the sync/async
    divide and return its result.

    THE single source of truth for how a background callback is dispatched, so
    the two transport paths can never drift on it (#2020, the #2016 / #1646
    parallel-path twin):

    - ``LiveViewConsumer._run_async_work`` (WebSocket) —
      ``python/djust/websocket.py``
    - ``ViewRuntime._execute_async_task`` (SSE + ``url_change``, and WS after
      the ADR-022 flip) — ``python/djust/runtime.py``

    Dispatch rules:

    - A coroutine FUNCTION (an ``async def`` handler under ``@background``, or a
      coroutine function passed to ``start_async``) is awaited directly on the
      event loop. Routing it through ``sync_to_async`` raises
      ``TypeError: sync_to_async can only be applied to sync functions`` — the
      exact #2001 failure that silently broke every async background task on the
      converged runtime path before #2016.
    - A sync callable is dispatched to a worker thread via ``sync_to_async``. If
      that sync callable itself returns a coroutine (a sync function that
      returned ``some_async()`` without awaiting it), the coroutine is awaited
      too — preserving the pre-v0.4.2 ``@background`` contract.
    """
    generation = getattr(owner, "_async_work_generation", 0)
    survives = is_surviving(callback)

    def cancelled() -> bool:
        return owner is not None and (
            getattr(owner, "_djust_child_disposed", False)
            or getattr(owner, "_async_work_generation", 0) != generation
        )

    if cancelled():
        if survives and getattr(owner, "_djust_child_disposed", False):
            # Decision 4 (#4182): a disposed view cannot be re-authorized, so a
            # survivor that had not started yet is not started. (One dropped
            # by ``cancel_async_all()`` was cancelled on purpose: no warning.)
            logger.warning(
                "survive_disconnect task on %s did not start: its view was disposed first",
                type(owner).__name__,
            )
        raise asyncio.CancelledError
    # ``sync_to_async`` copies the context into the worker thread, so the
    # disposed-view guard sees the owner on both paths.
    token = SURVIVING_OWNER.set(owner) if survives else None
    try:
        if iscoroutinefunction(callback):
            from djust._internal.state.held_rows import writes_by
            from ..observability.tracing import phase

            # A coroutine callback's writes mark its view, as a sync one's do (#4112).
            with phase("async"), writes_by(owner):
                result = await callback(*args, **(kwargs or {}))
        else:
            from ..sync_turn import sync_step

            result = await sync_to_async(sync_step(owner, "async", callback))(
                *args, **(kwargs or {})
            )
            if inspect.iscoroutine(result):
                result = await result
    except Exception as exc:
        if cancelled():
            if survives:
                log_survivor_failure(owner, exc)
            raise asyncio.CancelledError from None
        raise
    finally:
        if token is not None:
            SURVIVING_OWNER.reset(token)
    # A coroutine may swallow cancellation. Its stale result/error must still
    # not enter application completion handlers or produce a render.
    if cancelled():
        if survives:
            logger.debug(
                "survive_disconnect task on %s finished after its view was disposed; "
                "result discarded",
                type(owner).__name__,
            )
        raise asyncio.CancelledError
    return result


def log_survivor_failure(owner: Any, exc: BaseException) -> None:
    """Log a ``survive_disconnect=True`` task's failure after its view was
    disposed: nothing else will report it (#4182)."""
    if isinstance(exc, ViewDisposedError):
        # Framework-authored and value-free: names the class and the operation.
        logger.error("%s", exc)
        return
    from djust._internal.exposure.diagnostics import log_failure_for

    log_failure_for(
        logger,
        (owner,),
        exc,
        "survive_disconnect task on %s raised after its view was disposed or abandoned: %s",
        type(owner).__name__,
        exc,
        level="error",
        traceback=True,
    )


#: The run of a named task the current code belongs to. Each start of a name is
#: its own run, so cancelling one never reaches a later one of the same name.
_CURRENT_RUN: ContextVar[Any] = ContextVar("djust_async_run", default=None)


def register_async_run(view: Any, task_name: str) -> Any:
    """Record one run of ``task_name`` as running on ``view``; returns its identity.

    ``_async_running`` maps each running name to its runs. ``cancel_async()``
    and ``cancel_async_all()`` read it to know which runs to mark cancelled
    (#2969).
    """
    run = object()
    running = getattr(view, "_async_running", None)
    if running is None:
        running = {}
        try:
            view._async_running = running
        except AttributeError:  # pragma: no cover — slotted test doubles
            return run
    running.setdefault(task_name, set()).add(run)
    return run


def finish_async_run(view: Any, task_name: str, run: Any) -> None:
    """Forget a finished run, and any cancel mark it never consumed (it
    arrived while the task waited for the render lock, or the callback raised)."""
    running = getattr(view, "_async_running", None) or {}
    runs = running.get(task_name)
    if runs is not None:
        runs.discard(run)
        if not runs:
            del running[task_name]
    cancelled = getattr(view, "_async_cancelled", None)
    if cancelled:
        cancelled.discard(run)


@contextmanager
def in_async_run(run: Any) -> Iterator[None]:
    """Code run (and asyncio tasks created) inside belongs to ``run``."""
    token = _CURRENT_RUN.set(run)
    try:
        yield
    finally:
        _CURRENT_RUN.reset(token)


def spawn_async_task(
    view: Any, task_name: str, callback: Callable[..., Any], work: Coroutine[Any, Any, None]
) -> "asyncio.Future[None]":
    """Start ``work``, which runs ``callback``, as a run of ``task_name`` owned by ``view``.

    Every background-work dispatcher (the runtime's, the WS consumer's and the
    event batch's) starts its tasks here.
    """
    run = register_async_run(view, task_name)
    with in_async_run(run):
        future = asyncio.ensure_future(work)
    # A survive_disconnect=True callback is not cancelled with its view (#4182).
    track_async_task(view, future, callback)
    future.add_done_callback(lambda _fut: finish_async_run(view, task_name, run))
    return future


def consume_async_cancel(view: Any, task_name: str) -> bool:
    """True (and forget the mark) when the current run of ``task_name`` was
    cancelled via ``cancel_async`` / ``cancel_async_all``."""
    cancelled = getattr(view, "_async_cancelled", None)
    if not cancelled:
        return False
    for mark in (_CURRENT_RUN.get(), task_name):
        if mark is not None and mark in cancelled:
            cancelled.discard(mark)
            return True
    return False


def has_pending_async_work(view: Any) -> bool:
    """True when ``view`` has background work queued for after this turn.

    Drives the ``async_pending`` wire flag that keeps the client's loading
    state (``dj-loading``, ``dj-disable-with``, ``dj-lock``) up until the
    work's ``source="async"`` result frame arrives. ``start_async`` (and
    ``@background``, which calls it) queues into ``_async_tasks``. Every site
    that sets the flag must call this, so the transports cannot drift (#2963).
    """
    if view is None:
        return False
    return bool(getattr(view, "_async_tasks", None))


class AsyncWorkMixin:
    """
    Mixin that provides start_async() for running slow work after
    flushing current state to the client.

    The WebSocket consumer checks _async_tasks after sending patches.
    If set, it spawns the callbacks in background tasks and re-renders
    when done.

    Supports multiple concurrent async tasks with optional naming for
    tracking and cancellation.

    When the socket closes, an explicit-exposure root's ``start_async`` work
    is cancelled with the view, unless it was started with
    ``survive_disconnect=True`` (#4182). A legacy-exposure root's work runs
    to completion and its late result is discarded (#3234); a view whose work
    only serves the open page (a follower, a live feed) sets
    ``cancel_async_on_disconnect = True`` to have it cancelled
    (:meth:`cancel_async_all`) instead.
    """

    #: Cancel this legacy root's ``start_async`` work when its socket or SSE
    #: stream closes, instead of letting it run to completion. An
    #: explicit-exposure root is always disposed with its work. Work that must
    #: finish uses ``start_async(..., survive_disconnect=True)`` /
    #: ``@background(survive_disconnect=True)`` instead (#4182).
    cancel_async_on_disconnect: bool = False

    #: The 1.x single-task queue, ``self._async_pending = (fn, args, kwargs)``.
    #: 2.0 does not read it (#3515), so assigning it raises instead of the work
    #: silently never running (#4031). Use :meth:`start_async`.
    _async_pending = removed_instance_attribute("_async_pending")

    def start_async(
        self,
        callback: Callable[..., Any],
        *args: Any,
        name: Optional[str] = None,
        survive_disconnect: bool = False,
        **kwargs: Any,
    ) -> None:
        """
        Schedule a callback to run in a background thread after the
        current handler's state is flushed to the client.

        The callback receives the view instance as ``self`` (it should
        be a regular method on the view class). When it returns, the
        view is automatically re-rendered and patches are sent.

        Multiple tasks can run concurrently by providing unique names.
        Tasks with the same name will replace previously scheduled tasks
        with that name.

        Args:
            callback: A callable (typically a method on this view).
            *args: Positional arguments passed to the callback.
            name: Optional task name for tracking/cancellation.
                  If not provided, an auto-generated name is used.
            survive_disconnect: ``True`` lets the task run to completion when
                  the view is disposed (the connection closed, the user
                  navigated away; #4182). Its result is then discarded: no
                  ``handle_async_result``, no render, no session write
                  (#4211). After disposal, setting a declared ``state()``
                  field, ``push_event``, ``start_async`` or ``defer`` on the
                  view raises :class:`ViewDisposedError`; other attribute
                  writes are discarded with the view. ``cancel_async`` /
                  ``cancel_async_all`` cannot interrupt a running survivor and
                  only discard its result. While the view is still connected
                  the result renders as usual. A survivor disposed before it
                  started is not started.
            **kwargs: Keyword arguments passed to the callback. ``name`` and
                  ``survive_disconnect`` are reserved and never forwarded.

        Example::

            @event_handler
            def start_export(self, **kwargs):
                self.exporting = True
                self.start_async(self._run_export, format="csv", name="export")

            def _run_export(self, format="csv"):
                self.data = expensive_export(format)
                self.exporting = False

            def handle_async_result(self, name: str, result=None, error=None):
                '''Called when async task completes or fails.'''
                if error:
                    self.error_message = f"Export failed: {error}"
                    self.exporting = False
        """
        if type(survive_disconnect) is not bool:
            raise TypeError("start_async(survive_disconnect=...) must be True or False")
        refuse_if_disposed(self, "schedule more work")
        if getattr(self, "_djust_child_disposed", False):
            raise RuntimeError("Cannot schedule work on a disposed view")
        if not hasattr(self, "_async_tasks"):
            self._async_tasks = {}
            self._async_task_counter = 0

        # Generate name if not provided
        if name is None:
            name = f"_task_{self._async_task_counter}"
            self._async_task_counter += 1

        if survive_disconnect:
            callback = mark_surviving(callback)
        # A cancel that found nothing running must not skip this new task.
        cancelled = getattr(self, "_async_cancelled", None)
        if cancelled:
            cancelled.discard(name)
        self._async_tasks[name] = (callback, args, kwargs)

    def cancel_async(self, name: str) -> None:
        """
        Cancel a scheduled or running async task.

        If the task is still scheduled (not yet started), it will be removed.
        If the task is already running, it will be marked as cancelled so
        the re-render is skipped when it completes.

        Two important limitations:

        * **``name`` must match the name the task was scheduled under.** For
          ``start_async(cb, name="x")`` that is ``"x"``; for a bare
          ``@background`` handler it defaults to the handler's ``__name__``.
          A name that matches no scheduled/running task is a **silent no-op**
          — nothing is cancelled and nothing is raised. Pass the same string
          to ``start_async(name=...)`` and ``cancel_async(...)`` so they can
          never drift.
        * **It cannot interrupt a synchronous task that is already running.**
          A sync callback runs in a ``sync_to_async`` thread-pool slot and
          Python threads are not preemptible, so ``cancel_async`` can only
          drop a *not-yet-started* task or suppress a running one's final
          re-render — it cannot stop the loop body. To make generation
          interruptible, use an ``async def`` handler and check a flag between
          ``await``\\ s (the event loop can then dispatch the cancelling event
          mid-run).

        Args:
            name: The name of the task to cancel (must match ``start_async``).

        Example::

            @event_handler
            def cancel_export(self, **kwargs):
                self.cancel_async("export")  # matches start_async(name="export")
                self.exporting = False
                self.status = "Cancelled"
        """
        # Remove from scheduled tasks if present
        if hasattr(self, "_async_tasks") and name in self._async_tasks:
            del self._async_tasks[name]

        self._mark_async_cancelled(name)

    def _mark_async_cancelled(self, name: str) -> None:
        """Mark the runs of ``name`` that are under way as cancelled.

        With none under way the name itself is marked, for a task already taken
        off the queue but not yet running; the next ``start_async`` of that name
        removes the mark.
        """
        if not hasattr(self, "_async_cancelled"):
            self._async_cancelled: Set[Any] = set()
        runs = (getattr(self, "_async_running", None) or {}).get(name)
        self._async_cancelled.update(tuple(runs) if runs else (name,))

    def create_task(self, coro: Any, *, name: Optional[str] = None) -> "asyncio.Task[Any]":
        """Start ``coro`` as an asyncio task that lives as long as this view's work.

        For a task the view's own async code starts (a follower launched
        from an ``async def mount``, an async handler or a push handler)
        rather than through :meth:`start_async`. It is cancelled wherever
        ``start_async`` work is: :meth:`cancel_async_all`, an explicit root's
        disposal (disconnect, navigation), a legacy root's close with
        ``cancel_async_on_disconnect = True``, a discarded sticky child. Unlike
        ``start_async`` work, its result does not re-render the view; assign
        state and push, or call ``handle_async_result`` yourself.

        Must be called from the event loop (an ``async def`` hook); a sync
        handler runs on a worker thread and has no loop, so it raises
        ``RuntimeError`` there (use :meth:`start_async`).
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if inspect.iscoroutine(coro):
                coro.close()  # never awaited: don't warn about it at GC
            raise RuntimeError(
                "create_task() needs a running event loop: call it from an "
                "async def hook, or use start_async() from sync code"
            ) from None
        return self.track_task(loop.create_task(coro, name=name))

    def track_task(self, task: _TaskT) -> _TaskT:
        """Register a task the view's code created, so it is cancelled with
        this view's ``start_async`` work (see :meth:`create_task`). Returns
        ``task``. A finished task is forgotten.
        """
        if getattr(self, "_djust_child_disposed", False):
            cancel_on_owner_loop(task)
            return task
        tracked: Optional[Set["asyncio.Future[Any]"]] = self.__dict__.get("_tracked_tasks")
        if tracked is None:
            tracked = set()
            self._tracked_tasks = tracked
        tracked.add(task)
        task.add_done_callback(tracked.discard)
        return task

    def cancel_async_all(self) -> None:
        """
        Cancel every scheduled and running ``start_async`` task on this view.

        Tasks that have not started are dropped. Dispatched callbacks are cancelled
        cooperatively: the work generation advances, so a callback that
        completes afterwards cannot reach its completion handler or render,
        and each dispatched task is cancelled on its owning loop. Names that are
        actually running are also marked cancelled, so their re-render is
        skipped when they finish; a task started later under the same name is
        not cancelled in advance.

        Tasks registered with :meth:`create_task` / :meth:`track_task` are
        cancelled too.

        Like :meth:`cancel_async`, this cannot interrupt a synchronous callback
        mid-run, does not roll back application side effects, and does not
        cancel tasks the application created itself without registering them.

        The default ``StickyMixin._on_sticky_unmount()`` calls this when a
        sticky child is discarded (#2969).
        """
        self._async_work_generation = getattr(self, "_async_work_generation", 0) + 1
        tasks = getattr(self, "_async_tasks", None)
        if tasks:
            tasks.clear()
        else:
            self._async_tasks = {}
        running = getattr(self, "_async_running", None)
        if running:
            for name in tuple(running):
                self._mark_async_cancelled(name)
        handles = getattr(self, "_async_task_handles", None)
        if handles:
            pending = tuple(handles)
            handles.clear()
            for task in pending:
                cancel_on_owner_loop(task)
        tracked = self.__dict__.get("_tracked_tasks")
        if tracked:
            for task in tuple(tracked):
                cancel_on_owner_loop(task)

    def defer(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """
        Schedule a callback to run **once, after the current render+patch
        cycle** completes. Phoenix-style ``send(self(), :foo)`` semantics —
        useful for telemetry, post-render cleanup, or follow-up side
        effects that should fire after the user sees the change.

        Unlike :meth:`start_async`, ``defer``:

        * Runs synchronously in the same WebSocket message cycle (not in a
          background thread).
        * Does NOT trigger a re-render after the callback returns.
        * Is fire-once — every call appends to a queue that is drained and
          cleared after each ``_send_update`` returns.

        If the callback raises, the exception is logged at WARN with full
        traceback and execution continues to the next deferred callback —
        a deferred callback's failure must not break the WebSocket
        connection or the user's interactive flow.

        Async callbacks (``async def`` or coroutine-returning) are
        awaited inline, mirroring the existing
        :meth:`~djust.mixins.async_work.AsyncWorkMixin.start_async`
        async-detection pattern.

        Reentry semantics (calling ``defer()`` from a deferred callback):

            A callback that itself calls ``self.defer(other_cb)`` queues
            ``other_cb`` for the **next** render+patch cycle, NOT the
            current drain. This matches Phoenix ``send(self(), :foo)``
            semantics — the message is processed after the current handler
            returns. Implementation: :meth:`_drain_deferred` clears
            ``self._deferred_callbacks`` BEFORE iterating the snapshot, so
            re-entry into ``defer()`` writes to a fresh empty queue. This
            avoids unbounded loops (a callback that re-defers itself does
            NOT spin within a single drain) and gives users a predictable
            "next tick" mental model.

        Args:
            callback: Callable (typically a method on this view).
            *args: Positional arguments passed to the callback.
            **kwargs: Keyword arguments passed to the callback.

        Example::

            @event_handler
            def increment(self, **kwargs):
                self.count += 1
                self.defer(self._record_metric, action="increment")

            def _record_metric(self, action: str):
                # Fires after the patch reaches the client.
                metrics.increment(f"liveview.{action}", count=self.count)
        """
        refuse_if_disposed(self, "schedule more work")
        if getattr(self, "_djust_child_disposed", False):
            raise RuntimeError("Cannot defer work on a disposed view")
        if not hasattr(self, "_deferred_callbacks"):
            self._deferred_callbacks = []
        self._deferred_callbacks.append((callback, args, kwargs))

    def _drain_deferred(self) -> List[Tuple[Callable[..., Any], Tuple[Any, ...], Dict[str, Any]]]:
        """Pop and return the queued deferred callbacks; reset the queue.

        Called by :class:`~djust.websocket.LiveViewConsumer` immediately
        after each ``_send_update``. The drain is exception-isolated per
        callback — see :meth:`defer` for semantics.

        Returns the list of ``(callback, args, kwargs)`` tuples; consumers
        invoke each one. Returning the list (rather than invoking inline)
        keeps the mixin transport-agnostic — the HTTP path could call
        :meth:`_drain_deferred` after :meth:`render` if we ever want
        deferred-callback support there too.
        """
        callbacks: Optional[List[Tuple[Callable[..., Any], Tuple[Any, ...], Dict[str, Any]]]] = (
            getattr(self, "_deferred_callbacks", None)
        )
        if not callbacks:
            return []
        self._deferred_callbacks = []
        return callbacks

    def assign_async(
        self,
        name: str,
        loader: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """High-level async data loading with built-in loading / ok / failed state.

        Sets ``self.<name>`` to an :class:`~djust.async_result.AsyncResult` in
        the ``loading`` state immediately, then schedules ``loader`` via
        :meth:`start_async`. When the loader completes, ``self.<name>`` is
        replaced with ``AsyncResult.succeeded(result)`` (or
        ``AsyncResult.errored(exc)`` on failure) and the view re-renders.

        Templates read the state via the three mutually-exclusive flags::

            {% if metrics.loading %}<div class="skeleton"></div>{% endif %}
            {% if metrics.ok %}<div>{{ metrics.result.total_users }}</div>{% endif %}
            {% if metrics.failed %}<div class="error">{{ metrics.error }}</div>{% endif %}

        Multiple ``assign_async`` calls in the same handler load concurrently
        (each is an independent :meth:`start_async` task). Cancel via
        :meth:`cancel_async` using ``"assign_async:<name>"`` as the task name.

        Both synchronous and ``async def`` loaders are supported — coroutine
        functions are awaited on the consumer's event loop; sync functions run
        in a worker thread via ``sync_to_async``.

        Args:
            name: Attribute name to bind on ``self``. The loader's result is
                wrapped in an :class:`AsyncResult` and set at ``self.<name>``.
            loader: Callable (or async callable) that returns the payload.
            *args: Positional args forwarded to ``loader``.
            **kwargs: Keyword args forwarded to ``loader``.

        Example::

            class DashboardView(LiveView):
                def mount(self, request, **kwargs):
                    self.assign_async("metrics", self._load_metrics)
                    self.assign_async("notifications", self._load_notifications)

                def get_context_data(self, **kwargs):
                    context = super().get_context_data(**kwargs)
                    context.update(metrics=self.metrics, notifications=self.notifications)
                    return context

                def _load_metrics(self):
                    return expensive_query()
        """
        # Deferred import avoids a circular dependency at package-init time.
        from ..async_result import AsyncResult

        # Issue #793: concurrent same-name cancellation.
        # Each assign_async() call bumps a per-attribute generation
        # counter. The runner captures the counter at creation time and
        # only writes the AsyncResult back if the captured generation
        # still matches — older in-flight loaders become no-ops and
        # can't overwrite a fresher pending state with stale data.
        if not hasattr(self, "_assign_async_gens"):
            self._assign_async_gens: Dict[str, int] = {}
        self._assign_async_gens[name] = self._assign_async_gens.get(name, 0) + 1
        gen = self._assign_async_gens[name]

        setattr(self, name, AsyncResult.pending())

        def _superseded() -> bool:
            return self._assign_async_gens.get(name) != gen

        if inspect.iscoroutinefunction(loader):

            async def _async_runner() -> None:
                try:
                    result = await loader(*args, **kwargs)
                    if _superseded():
                        logger.debug("assign_async(%s) succeeded but superseded — discarding", name)
                        return
                    setattr(self, name, AsyncResult.succeeded(result))
                except Exception as exc:  # noqa: BLE001 — surface loader failures in AsyncResult
                    from djust._internal.exposure.diagnostics import log_failure_for

                    # The loader is application code and this runs as a
                    # background task with no turn scope, so the owner check
                    # is explicit (ADR-038).
                    if _superseded():
                        log_failure_for(
                            logger,
                            (self,),
                            exc,
                            "assign_async(%s) raised but superseded — discarding: %s",
                            name,
                            exc,
                            level="debug",
                        )
                        return
                    setattr(self, name, AsyncResult.errored(exc))
                    log_failure_for(
                        logger,
                        (self,),
                        exc,
                        "assign_async loader for %s raised: %s",
                        name,
                        exc,
                        level="debug",
                    )

            self.start_async(_async_runner, name=f"assign_async:{name}")
        else:

            def _sync_runner() -> None:
                try:
                    result = loader(*args, **kwargs)
                    if _superseded():
                        logger.debug("assign_async(%s) succeeded but superseded — discarding", name)
                        return
                    setattr(self, name, AsyncResult.succeeded(result))
                except Exception as exc:  # noqa: BLE001 — surface loader failures in AsyncResult
                    from djust._internal.exposure.diagnostics import log_failure_for

                    # The loader is application code and this runs as a
                    # background task with no turn scope, so the owner check
                    # is explicit (ADR-038).
                    if _superseded():
                        log_failure_for(
                            logger,
                            (self,),
                            exc,
                            "assign_async(%s) raised but superseded — discarding: %s",
                            name,
                            exc,
                            level="debug",
                        )
                        return
                    setattr(self, name, AsyncResult.errored(exc))
                    log_failure_for(
                        logger,
                        (self,),
                        exc,
                        "assign_async loader for %s raised: %s",
                        name,
                        exc,
                        level="debug",
                    )

            self.start_async(_sync_runner, name=f"assign_async:{name}")
