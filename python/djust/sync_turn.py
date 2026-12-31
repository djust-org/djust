"""``DJUST_CONFIG["sync_turn_wrapper"]``: a scope around each sync step.

A turn (``djust.turns``) runs a view's sync code in separate hops: the event
handler, ``mount``, ``handle_params``, a ``start_async`` callback and its
``handle_async_result``, ``handle_tick``, and the render as a whole (#4276):
its ``get_context_data()``, the JIT that evaluates the QuerySets the context
holds, the normalize pass, and the Rust render's walks of the models the
template reads (a relation it follows is a query), the
authorization checks (``check_permissions``, ``get_object`` and
``has_object_permission``) and the ``on_mount`` / ``connected`` /
``disconnected`` lifecycle hooks, and the calls into a configured state store
(``DJUST_STATE_STORE``). Between the hops the turn awaits, and with
``worker_threads`` the pool thread runs other sessions' hops. A ``LIVEVIEW_MIDDLEWARE`` therefore cannot hold a
database transaction (or any thread-bound state) for the turn: it would span
those awaits and leak into the other sessions' hops.

The wrapper is the supported place for it. It is a callable
``wrapper(view, step, turn)`` that returns a context manager; djust enters it
ON THE THREAD that runs the step, immediately around the step, so whatever it
opens is opened and closed inside one sync call and never spans an await::

    # settings.py
    DJUST_CONFIG = {"sync_turn_wrapper": "myapp.db.caller_scope"}

    # myapp/db.py
    from contextlib import nullcontext
    from django.db import transaction

    def caller_scope(view, step, turn):
        if turn is not None and turn.transport == "http":
            return nullcontext()        # the request's own transaction holds
        return transaction.atomic()     # e.g. then SET LOCAL the caller

``step`` is one of :data:`SYNC_STEPS`. ``view`` is the view (or component)
whose code runs; ``turn`` is :func:`djust.turns.current_turn` (``None`` when the
step runs outside a turn, such as a ``start_async`` callback after its start
turn ended). A step that runs inside another step on the same thread (a handler
that calls ``get_context_data()``) does not enter the wrapper again.

An ``async def`` handler or hook runs on the event loop and is not wrapped:
its own ``sync_to_async`` calls are the app's to scope. A ``sync_safe`` view's
render runs on the loop, so its wrapper runs there too.

A hop is one wrapper entry, not one step name: a ``start_async`` callback and
the ``handle_async_result`` call that follows it are two hops, each entered on
its own (the awaits between them are the point of the wrapper).

Reported downstream by Point Guard (N-30): Postgres row-level security sets
the caller per transaction, so a socket turn that reads rows needs each sync
hop in a transaction with the caller set.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from typing import Any, Callable, ContextManager, Optional, Tuple, TypeVar

from djust._internal.state.component_ids import render_ids
from djust._internal.state.held_rows import (
    RECORDED_STEPS,
    attributed,
    is_marked,
    mark_generation,
    reading,
    refresh_for_render,
    unmark,
    writes_by,
)
from djust._internal.transport.query_budget import budgeted, hop
from .observability import tracing

logger = logging.getLogger(__name__)

__all__ = [
    "SYNC_STEPS",
    "SyncTurnWrapper",
    "guarded_step",
    "run_guarded_step",
    "run_sync_step",
    "run_teardown_step",
    "sync_step",
]

#: Every ``step`` the wrapper is called with.
#:
#: ``"async"`` covers a ``start_async`` callback AND the ``handle_async_result``
#: that receives its outcome; ``"tick"`` is ``handle_tick`` (#3625).
#:
#: ``"auth"`` is an authorization decision that runs application code: the
#: view-level check (``check_permissions``, Django's access mixins and the
#: decorators replayed from ``dispatch``) and the object-permission check
#: (``get_object`` and ``has_object_permission``). ``"lifecycle"`` is the
#: connection lifecycle: the ``on_mount`` hooks, ``connected()`` and
#: ``disconnected()`` (#3637).
#:
#: ``"state_store"`` is a call into the project's state store
#: (``DJUST_STATE_STORE``, :mod:`djust.state_store`): the load of a view's
#: saved state, its save after a turn and the deletion of evicted states. It
#: is entered only when a store outside the session is configured (#4132).
SYNC_STEPS = frozenset(
    {
        "event",
        "mount",
        "handle_params",
        "hook",
        "async",
        "tick",
        "render",
        "auth",
        "lifecycle",
        "state_store",
    }
)

SyncTurnWrapper = Callable[[Any, str, Any], ContextManager[Any]]

_T = TypeVar("_T")

#: The step entered on this thread's current call, so a nested step does not
#: enter the wrapper again.
_active_step: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "djust_sync_step", default=None
)

#: The view whose ``"render"`` step this thread's current call is in, so a
#: render step nested in it (the ``get_context_data()`` inside
#: ``_sync_state_to_rust`` inside a ``render*`` method, #4276) just runs.
_rendering: contextvars.ContextVar[Any] = contextvars.ContextVar("djust_render_step", default=None)

_resolved: Optional[Tuple[Any, SyncTurnWrapper]] = None


def _wrapper() -> Optional[SyncTurnWrapper]:
    """The configured wrapper, imported once per configured value."""
    global _resolved
    from .config import config

    raw = config.get("sync_turn_wrapper")
    if not raw:
        return None
    cached = _resolved
    if cached is not None and cached[0] is raw:
        return cached[1]
    if isinstance(raw, str):
        from django.utils.module_loading import import_string

        wrapper = import_string(raw)
    else:
        wrapper = raw
    if not callable(wrapper):
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured("DJUST_CONFIG['sync_turn_wrapper'] must be callable")
    _resolved = (raw, wrapper)
    return wrapper


def _is_async(fn: Callable[..., Any]) -> bool:
    """Whether calling ``fn`` returns a coroutine (it must never be wrapped).

    An ``async def`` hook runs on the event loop. Wrapping it in a plain function
    (``functools.wraps`` copies the name but not the coroutine-ness) would hide it
    from ``sync_to_async``, which refuses a coroutine function with a ``TypeError``
    when no wrapper is configured: with one the hook body would silently never run
    (#3637 review).
    """
    from djust._internal.transport.view_hooks import is_async_hook

    return is_async_hook(fn)


def _meter(view: Any, step: str, fn: Callable[..., Any]) -> Any:
    """The query-budget meter for this hop, or ``None`` (``djust._internal.transport.query_budget``).

    ``None`` is the answer for every view that declares no ``query_budget``
    (``hop`` reads one class attribute and returns).
    """
    return hop(view, step, fn)


def _embedded(view: Any) -> bool:
    from .auth._login_required_middleware import is_embedded

    return is_embedded(view)


def run_sync_step(view: Any, step: str, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Call ``fn(*args, **kwargs)`` on this thread inside the configured wrapper.

    A view that declares a ``query_budget`` also has the hop's queries counted
    here (``djust._internal.transport.query_budget``), inside the wrapper so a transaction the
    wrapper opens is not charged to the step.

    A step that writes to the database marks the view, and its reads (and a
    ``"render"`` step's) enter the view's read set. The view's next
    ``"render"`` step first decides whether to empty everything it holds; the
    mark is cleared when that render returns (only if no newer mark was made
    meanwhile), and kept when it raises (``djust._internal.state.held_rows``, #4112).

    The step is a phase of a traced turn (``djust.observability.tracing``).
    """
    if not tracing.recording() or (
        step == "render" and view is not None and _rendering.get() is view
    ):
        return _enter_step(view, step, fn, *args, **kwargs)
    with tracing.phase(step, fn):
        return _enter_step(view, step, fn, *args, **kwargs)


def _enter_step(view: Any, step: str, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    if step == "render":
        if view is not None and _rendering.get() is view:
            # Nested in this view's own render step: that step already entered
            # the wrapper and the meter, refreshed a marked view and will
            # unmark it when the whole render returns (#4276).
            return fn(*args, **kwargs)
        rendering = _rendering.set(view)
        try:
            with reading(view):
                if not is_marked(view):
                    return _run_step(view, step, fn, *args, **kwargs)
                generation = mark_generation(view)
                refresh_for_render(view)
                result = _run_step(view, step, fn, *args, **kwargs)
                unmark(view, generation)
                return result
        finally:
            _rendering.reset(rendering)
    if step in RECORDED_STEPS and view is not None and not _is_async(fn):
        if step == "mount" and not _embedded(view):
            # The components ``mount()`` builds get ids that are the same on every
            # request (#4114). An embedded child has no view_id yet: random ids.
            with writes_by(view), render_ids(view, "mount"):
                return _run_step(view, step, fn, *args, **kwargs)
        with writes_by(view):
            return _run_step(view, step, fn, *args, **kwargs)
    return _run_step(view, step, fn, *args, **kwargs)


def _run_step(view: Any, step: str, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    wrapper = _wrapper()
    meter = _meter(view, step, fn)
    if (wrapper is None and meter is None) or _active_step.get() is not None or _is_async(fn):
        return fn(*args, **kwargs)
    from .turns import current_turn

    token = _active_step.set(step)
    try:
        if wrapper is None:
            with meter:
                return fn(*args, **kwargs)
        with wrapper(view, step, current_turn()):
            if meter is None:
                return fn(*args, **kwargs)
            with meter:
                return fn(*args, **kwargs)
    finally:
        _active_step.reset(token)


def sync_step(view: Any, step: str, fn: Callable[..., _T]) -> Callable[..., _T]:
    """``fn`` as a callable that runs inside the wrapper (for ``sync_to_async``).

    Returns ``fn`` itself when no wrapper is configured and ``view`` declares no
    ``query_budget`` (for a step that may write, ``fn`` with its statements
    attributed to ``view``, ``djust._internal.state.held_rows``), and when ``fn`` is an
    ``async def`` (not a sync step; ``sync_to_async`` then refuses it exactly as
    it does with no wrapper).
    """
    if _is_async(fn):
        return fn
    if step in ("render", "mount") and view is not None:
        # The render's reads enter the view's read set, and a marked view is
        # reset first; a mount numbers the components it builds (#4114): both in
        # ``run_sync_step`` (#4112).
        @functools.wraps(fn)
        def rendering(*args: Any, **kwargs: Any) -> _T:
            return run_sync_step(view, step, fn, *args, **kwargs)

        return rendering
    if _wrapper() is None and not budgeted(view):
        if step in RECORDED_STEPS:
            return tracing.traced(step, attributed(view, fn))
        return tracing.traced(step, fn)

    @functools.wraps(fn)
    def stepped(*args: Any, **kwargs: Any) -> _T:
        return run_sync_step(view, step, fn, *args, **kwargs)

    return stepped


def run_guarded_step(
    view: Any, step: str, fn: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    """:func:`run_sync_step` for a step whose outcome is an allow / deny verdict.

    A context manager may suppress an exception (``__exit__`` returning true).
    For an ordinary step that is the wrapper's business, but for a verdict it
    would turn a denial into a pass: ``with wrapper: return check()`` falls off
    the end, so the caller sees ``None`` ("no redirect", "mount may proceed").
    Here a body that did not run to completion makes the call raise
    :class:`~django.core.exceptions.PermissionDenied` instead, so a wrapper can
    never open a way through an authorization check (#3637). Any exception the
    wrapper itself raises, on entry or on exit, propagates as for every step;
    each caller already treats a non-``PermissionDenied`` failure as a denial.
    """
    if _wrapper() is None or _active_step.get() is not None or _is_async(fn):
        # No wrapper to suppress anything: the step is run bare, or only metered
        # when ``view`` declares a ``query_budget``.
        if budgeted(view):
            return run_sync_step(view, step, fn, *args, **kwargs)
        with tracing.phase(step):
            return fn(*args, **kwargs)
    completed: list = []

    def verdict() -> _T:
        result = fn(*args, **kwargs)
        completed.append(None)
        return result

    result = run_sync_step(view, step, verdict)
    if not completed:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("The sync_turn_wrapper suppressed a failed authorization step")
    return result


def guarded_step(view: Any, step: str, fn: Callable[..., _T]) -> Callable[..., _T]:
    """``fn`` as a callable that runs through :func:`run_guarded_step`.

    Returns ``fn`` itself when no wrapper is configured and ``view`` declares no
    ``query_budget``, or ``fn`` is ``async def``.
    """
    if _is_async(fn):
        return fn
    if _wrapper() is None and not budgeted(view):
        return tracing.traced(step, fn)

    @functools.wraps(fn)
    def stepped(*args: Any, **kwargs: Any) -> _T:
        return run_guarded_step(view, step, fn, *args, **kwargs)

    return stepped


def _on_event_loop() -> bool:
    """Whether this thread is running an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def run_teardown_step(
    view: Any, step: str, fn: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    """Run a view's teardown ``fn`` inside the wrapper, off the event loop only.

    The teardown of a released view calls application hooks
    (``_on_sticky_unmount``, ``_cleanup_on_unregister``, ``_cleanup_uploads``).
    Where the release runs on a worker thread (SSE: ``sync_to_async(release_root_view)``,
    and ``shutdown()`` reached through ``abandon()`` / ``response.close()``) those
    hooks read the database exactly like any other sync hop, so they get the same
    scope. Where it runs on the event loop (the WebSocket release, and
    ``shutdown()`` called from the loop) the call is NOT wrapped: a wrapper that
    opens a transaction would itself raise on the loop (the ORM refuses to run
    there), and a hook that queries on the loop fails with or without a wrapper.

    Two differences from :func:`run_sync_step`, both because a teardown must go on:

    * a wrapper that raises before the body starts does not skip it. The failure is
      logged and the body runs without the scope (before this step existed, the
      hooks ran without one);
    * a wrapper that raises after the body finished is logged, not propagated: the
      view is already released.

    A failure of the body itself propagates, as for any step.
    """
    if _wrapper() is None or _active_step.get() is not None or _on_event_loop() or _is_async(fn):
        return fn(*args, **kwargs)
    started: list = []
    finished: list = []

    def body() -> _T:
        started.append(None)
        result = fn(*args, **kwargs)
        finished.append(result)
        return result

    try:
        return run_sync_step(view, step, body)
    except Exception as exc:  # noqa: BLE001 — see below: only a wrapper failure is absorbed
        if started and not finished:
            raise  # the teardown's own failure
        from djust._internal.exposure.diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "The sync_turn_wrapper failed around a %s teardown: %s",
            step,
            exc,
            level="warning",
        )
        if finished:
            return finished[0]
        return fn(*args, **kwargs)
