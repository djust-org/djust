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
import collections  # noqa: F401
import contextlib  # noqa: F401
import contextvars
import hashlib  # noqa: F401
import inspect  # noqa: F401
import logging
import os
import re
import sys  # noqa: F401
import threading
import time  # noqa: F401
import weakref
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from types import MappingProxyType  # noqa: F401
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,  # noqa: F401
    Awaitable,
    Callable,
    ContextManager,
    Dict,
    List,
    Optional,
    Protocol,  # noqa: F401
    Tuple,
    Union,  # noqa: F401
    runtime_checkable,  # noqa: F401
)
from urllib.parse import unquote, urlsplit  # noqa: F401

from asgiref.sync import sync_to_async

from djust._internal.render import shared_render as _shared_render  # noqa: F401
from djust._internal.render.background_render import (  # noqa: F401
    snapshot_delivers_nothing,
    sync_reports_render_needed,
)
from djust._internal.state import per_turn as _per_turn  # noqa: F401
from djust._internal.state.held_rows import rows_written, writes_by  # noqa: F401
from djust._internal.transport.params_form import run_handle_params  # noqa: F401
from djust._internal.transport.protocol import PROTOCOL_VERSION  # noqa: F401
from djust._internal.transport.view_hooks import call_async_result, call_hook  # noqa: F401

if TYPE_CHECKING:
    from djust._internal.exposure.children import ChildStateSession  # noqa: F401
    from djust._internal.transport.async_batch import AsyncBatch  # noqa: F401
    from djust._internal.transport.server_turn import ServerWork  # noqa: F401

from djust._class_snapshot import attribute_names  # noqa: F401
from djust._internal.state.late_save import LateSaveDropped
from djust._internal.transport.turn_ports import RuntimeTurnPort  # noqa: F401
from djust.rate_limit import ConnectionRateLimiter  # noqa: F401
from djust.security import handle_exception, sanitize_for_log  # noqa: F401
from djust.security.error_handling import event_error_ref  # noqa: F401
from djust.serialization import fast_json_loads  # noqa: F401
from djust.turns import Turn, current_turn, run_turn  # noqa: F401
from djust.validation import (  # noqa: F401
    validate_handler_params,
    validated_call_arguments,
)
from djust.websocket_utils import (  # noqa: F401
    _call_handler,
    _safe_error,
    _validate_event_security,
    get_handler_coerce_setting,
)

# How long an explicit turn waits for its own state save, by default (#4098).
#
# An ADR-038 explicit save is the turn's commit: the success frame is withheld
# until storage has the state. The turn waits this long for the save, under
# the runtime's event lock, so the next event of the same page starts after
# it: back-to-back events all take effect in order, each with its own frame.
#
# Until #4098 this was 0.150, inherited from the best-effort legacy save
# (#1475) that 2.0 removed. For an explicit turn that was too tight: one slow
# fsync or a loaded process (#3200 measured a p95 near 200 ms) had the
# event's frame replaced by a transient ``state_error`` and a later full-HTML
# catch-up. 2 s absorbs those spikes, so nearly every event keeps its own
# frame.
#
# It is deliberately NOT the 10 s stuck cap. While a turn waits, the page's
# event lock is held: later events queue behind it with no timeout of their
# own, a single-view socket's receive loop is in that turn, ticks and
# ``db_notify`` turns are skipped and pushes are queued. With storage that is
# slow but working (2 s writes) a 10 s wait would answer event k after about
# k x 2 s and never escalate. Past this deadline the deferral path of #3200
# takes over instead (:class:`ExplicitSaveDeferred`): a transient error, one
# catch-up turn that saves the newest state, and the reload error after
# ``_EXPLICIT_MAX_DEFERRALS`` deferrals in a row, so stuck storage is reported
# within seconds. ``DJUST_EXPLICIT_STATE_SAVE_TIMEOUT`` changes it.
#
# The deadline counts only the save's own running time, never its queueing on
# the Django thread: see explicit_state_save_timeout / _run_explicit_save.
#
# It stays a module constant, read at call time, so a test can change it.
EVENT_STATE_SAVE_TIMEOUT_S = 2.0


logger = logging.getLogger("djust.runtime")


def explicit_state_save_timeout() -> float:
    """The storage deadline of an explicit turn's save, in seconds (#3200).

    ``DJUST_EXPLICIT_STATE_SAVE_TIMEOUT`` when set to a valid value, otherwise
    :data:`EVENT_STATE_SAVE_TIMEOUT_S` (2 s since #4098). The constant is read
    at call time, so a test that changes it changes this. An invalid setting falls back to the
    default rather than failing every save; system check ``djust.C024``
    reports it at startup.
    """
    from django.conf import settings

    from djust._internal.exposure.sessions import valid_explicit_state_save_timeout

    value = getattr(settings, "DJUST_EXPLICIT_STATE_SAVE_TIMEOUT", None)
    if valid_explicit_state_save_timeout(value):
        return float(value)
    return EVENT_STATE_SAVE_TIMEOUT_S


#: The static error an explicit turn sends when its save outran the deadline
#: (or waited too long for a save thread).
#: Not "reload": the values are kept and the next turn saves them (#3200).
_EXPLICIT_SAVE_DEFERRED_MESSAGE = (
    "Your last change is still being saved. It will appear with your next update."
)


class ExplicitSaveDeferred(Exception):
    """An explicit save outran its storage deadline (#3200).

    Transient, and distinct from a refused or failed save. The turn's values
    are still on the view. If the save started, it keeps running in the Django
    thread (sync work cannot be cancelled) and usually lands; the next save of
    the same runtime waits for it first, so it can never overwrite a newer one.

    ``work`` is that running save (``None`` when this save never started,
    because the previous one was still running at the deadline).

    ``waited`` is the storage deadline the turn waited out, in seconds:
    ``None`` when no storage time was used (the save was still queued for a
    pool thread at the start bound). A turn that waited the stuck cap (a
    deadline configured at 10 s) has nothing left to promise, so its deferral
    is the reload error (#4098).
    """

    work: "Optional[asyncio.Future[None]]" = None
    waited: Optional[float] = None


async def _await_save(work: "asyncio.Future[None]", timeout: float) -> None:
    """Wait up to ``timeout`` for ``work`` without cancelling it.

    Raises ``asyncio.TimeoutError`` when it is still running at the deadline
    and re-raises whatever it raised when it finished in time.

    This is the ``wait_for(shield(work))`` shape minus ``shield``. Since
    Python 3.14 a shield whose waiter has gone adds a done callback to the
    inner future that hands its exception to the loop's exception handler, and
    the ``asyncio`` logger then writes that exception's message and traceback
    at ERROR (``OSError exception in shielded future``). A save that outruns
    its deadline and then fails is exactly that case, and a storage exception
    can carry server-only values: this module reports the failure without them
    (:func:`_log_unobserved_save_failure`) and must be the only reporter.
    ``asyncio.wait`` leaves ``work`` alone on timeout and on cancellation, so
    the save keeps running and nothing else observes its failure.
    """
    done, _pending = await asyncio.wait({work}, timeout=timeout)
    if not done:
        raise asyncio.TimeoutError
    work.result()


def _log_unobserved_save_failure(work: "asyncio.Future[None]") -> None:
    """Report a save failure nobody is waiting for any more (value-free)."""
    if work.cancelled() or work.exception() is None:
        return
    if isinstance(work.exception(), (LateSaveDropped, _WorkReleased)):
        return  # a logged-out session (#3247), or released work (#4211): nothing failed
    logger.warning("State save failed after its turn stopped waiting")


def _detach_from_finished_request() -> None:
    """Stop routing a detached task's sync calls to the request that spawned it.

    A task created while an HTTP request is being served through an
    ``async_to_sync`` bridge (the SSE message POST) inherits that request's
    asgiref routing: ``AsyncToSync.executors.current``, the request thread's
    ``CurrentThreadExecutor``, and its per-request ``ThreadSensitiveContext``.
    Both die with the request. After that every ``sync_to_async`` in the task
    raises "CurrentThreadExecutor already quit or is broken", or is queued on
    a thread that never runs it (#3200 review: the SSE catch-up and background
    turns). Called at the start of tasks that outlive their turn, it routes
    their sync work to the loop's default sync thread instead, which is where
    a WebSocket session's work runs.

    Without a bridge (an all-async middleware stack) the task kept the
    request's ``ThreadSensitiveContext``, so its sync work ran on the
    request's executor, and a callback still running when the POST ended
    blocked the event loop in that context's ``__aexit__`` (#3212). That case
    is detached too. A WebSocket worker-pool slot (#3074) and a
    ``PooledHTTP`` slot are long-lived and left alone.
    """
    if _in_request_scoped_executor():
        _leave_request_executors()


def _in_request_scoped_executor() -> bool:
    """Whether thread-sensitive calls made here run on executors a request owns.

    Django's ASGI handler serves every HTTP request inside a per-request
    ``ThreadSensitiveContext``, whose single-thread executor is shut down, and
    WAITED for, when the request ends. Under a sync middleware stack the
    calls go to the ``async_to_sync`` bridge thread of the request instead.
    A WebSocket session's worker-pool slot (#3074) and a ``PooledHTTP`` slot
    (#3114) are long-lived and never shut down, so they do not count.
    """
    from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext

    if getattr(AsyncToSync.executors, "current", None) is not None:
        return True
    return isinstance(SyncToAsync.thread_sensitive_context.get(None), ThreadSensitiveContext)


def _leave_request_executors() -> None:
    """Route this context's thread-sensitive calls to the loop's default sync
    thread. Both writes are context-local (an asgiref ``Local`` and a
    contextvar), so only the context this runs in is changed."""
    from asgiref.sync import AsyncToSync, SyncToAsync

    AsyncToSync.executors.current = None
    SyncToAsync.thread_sensitive_context.set(None)  # type: ignore[arg-type]


#: Threads for saves made inside a request's executors (#3212). A pool, not
#: one thread: one hung store write must not hold every other session's save
#: (review B2). A runtime has at most one save in flight
#: (:func:`_run_explicit_save`), so a pool keeps each view's saves ordered.
_SAVE_POOL_SIZE = min(32, (os.cpu_count() or 1) * 4)
_save_executor: Optional[ThreadPoolExecutor] = None
_save_executor_lock = threading.Lock()


def _close_old_connections_quietly() -> None:
    from django.db import close_old_connections

    try:
        close_old_connections()
    except Exception:  # noqa: BLE001 - never fail a save over connection hygiene
        # Value-free: a database error's message can carry query values.
        logger.warning("djust state save: close_old_connections() failed")


def _run_with_connection_hygiene(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """One job on a long-lived save thread, bracketed like a request (#3095).

    A request thread gets ``close_old_connections()`` from
    ``request_started``/``request_finished``; these threads live as long as
    the process, so without it ``CONN_MAX_AGE`` and ``CONN_HEALTH_CHECKS``
    never apply and a connection broken under a thread (a failover, an idle
    timeout) stays broken for every later save on it (review B1).
    """
    _close_old_connections_quietly()
    try:
        return fn(*args, **kwargs)
    finally:
        _close_old_connections_quietly()


class _SaveExecutor(ThreadPoolExecutor):
    """The save pool: every job runs with the connection hygiene above."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        return super().submit(_run_with_connection_hygiene, fn, *args, **kwargs)


def _request_save_executor() -> ThreadPoolExecutor:
    """The long-lived pool for saves made inside a request's executors.

    Every thread is started here, from an EMPTY context: on Python 3.14+ a new
    thread copies its starter's context, and these live as long as the
    process (the worker pool does the same, #3114). ``ThreadPoolExecutor``
    starts a thread only when none is idle, so the warm-up jobs hold a barrier
    until all of them run at once.
    """
    global _save_executor
    with _save_executor_lock:
        if _save_executor is None:
            size = _SAVE_POOL_SIZE
            executor = _SaveExecutor(max_workers=size, thread_name_prefix="djust-state-save")
            barrier = threading.Barrier(size)

            def warm() -> None:
                try:
                    barrier.wait(timeout=5)
                except threading.BrokenBarrierError:
                    # A warm-up that timed out only leaves a thread to start lazily.
                    pass

            empty = contextvars.Context()
            for _ in range(size):
                empty.run(ThreadPoolExecutor.submit, executor, warm)
            _save_executor = executor
        return _save_executor


def _spawn_save(run: Callable[[], None]) -> "asyncio.Future[None]":
    """Start ``run`` in a Django thread, outside any request's executors (#3212).

    A save can outlive the turn that started it (its deadline passed, or the
    turn was cancelled). Run on a request's executor, it then held the
    request's end: ``ThreadSensitiveContext.__aexit__`` waits for the executor,
    which blocked the EVENT LOOP on the SSE event POST until storage answered,
    and under sync middleware it held the request's bridge thread. Inside a
    request's executors the save therefore runs on a dedicated pool of its
    own, so a request ends when its turn does. It is not the loop's shared
    sync thread: the request's own sync code may be running there, waiting for
    this turn. Anywhere else (a WebSocket session, a ``PooledHTTP`` request)
    the thread is unchanged. Saves of one runtime stay ordered either way
    (:func:`_run_explicit_save`).

    A pool save can still be running after its request ended, when another
    request may have logged the user out. Its session writes re-check the
    session first (:mod:`djust._late_save`, #3247).
    """
    if not _in_request_scoped_executor():
        return asyncio.ensure_future(sync_to_async(run)())
    from djust._internal.state.late_save import detached

    call = sync_to_async(detached(run), thread_sensitive=False, executor=_request_save_executor())
    return asyncio.ensure_future(call())


#: How long a REQUEST-SCOPED save (the SSE/HTTP pool) may wait for a thread
#: before its turn is deferred (#3212). Strictly below the 10 s stuck cap, so a
#: first deferral is transient. WebSocket saves keep #3206's unbounded queue
#: wait on their session's thread (#3229 re-review R1).
_SAVE_START_TIMEOUT_S = 5.0

#: When each save started RUNNING (loop time), keyed by its future. "Stuck"
#: (the terminal escalation) counts from here, not from when it was queued,
#: and the entry follows the future when a new runtime inherits it (SSE
#: navigation or reconnect).
_save_started_at: "weakref.WeakKeyDictionary[asyncio.Future[None], float]" = (
    weakref.WeakKeyDictionary()
)


def _save_running_for(pending: "Optional[asyncio.Future[None]]") -> float:
    """Seconds ``pending`` has been running; 0 while queued or when done."""
    if pending is None or pending.done():
        return 0.0
    started = _save_started_at.get(pending)
    if started is None:
        return 0.0
    return asyncio.get_running_loop().time() - started


#: The page's notice when its changes could not be saved three times in a row
#: (#4164 item 1). Transient: the values are kept and saving goes on.
_UNSAVED_NOTICE_MESSAGE = "Your recent changes are not saved yet. Saving keeps trying."

#: Consecutive refused authorizations after which a flush forgets the change
#: (a logout). Fewer would drop it on one ``cache``-engine blip, which reads
#: as an empty session (design: save frequency, review finding 5).
_REFUSALS_BEFORE_FORGET = 3

#: How long the interval flush waits for a connection's turn locks before it
#: tries again a moment later (a turn in progress holds them).
_STATE_FLUSH_LOCK_WAIT_S = 0.1
_STATE_FLUSH_RETRY_S = 0.5
#: Flushes made while the connection is up: a busy connection or a failure
#: is retried, and a refusal is final only when it repeats. The interval's,
#: and a reconnect's request to save (#4164 item 1).
_LIVE_FLUSHES = ("interval", "flush_request")
#: A flush request waits this long for the turn locks: within the
#: reconnect's own wait (``_state_flush_request.WAIT_S``), so the save can
#: still land before the reconnect restores.
_FLUSH_REQUEST_LOCK_WAIT_S = 0.5


#: Every runtime holding a change no save has written, in this process: what
#: the shutdown flush (:func:`flush_unsaved_states`) writes. Weak: a runtime
#: that is gone has nothing to flush.
_UNSAVED_RUNTIMES: "weakref.WeakSet[Any]" = weakref.WeakSet()


#: The whole shutdown flush, every runtime together, gets this long: a
#: server's graceful timeout is short, and a stalled store must not hold it.
SHUTDOWN_FLUSH_DEADLINE_S = 5.0


async def flush_unsaved_states(reason: str = "shutdown", deadline: Optional[float] = None) -> int:
    """Flush every runtime of this process that holds an unsaved change.

    For a server that stops without closing its sockets first (the close
    flushes them): ``djust.lifespan`` runs it before the application's own
    shutdown hooks. All at once, the whole of it (authorization included)
    bounded by ``deadline`` (:data:`SHUTDOWN_FLUSH_DEADLINE_S`); what has not
    finished then is abandoned and counted in one WARNING, without values.
    Returns how many were written. Never raises.
    """
    runtimes = list(_UNSAVED_RUNTIMES)
    if not runtimes:
        return 0
    limit = SHUTDOWN_FLUSH_DEADLINE_S if deadline is None else deadline
    tasks = [asyncio.ensure_future(runtime.flush_state(reason=reason)) for runtime in runtimes]
    done, pending = await asyncio.wait(tasks, timeout=limit)
    for task in pending:
        task.cancel()
    written = 0
    failed = 0
    for task in done:
        if task.cancelled() or task.exception() is not None or not task.result():
            failed += 1
        else:
            written += 1
    if pending or failed:
        logger.warning(
            "djust: view state of %d connection(s) not saved at %s (%d did not finish within "
            "%s s, %d failed); they restore their last save",
            len(pending) + failed,
            reason,
            len(pending),
            limit,
            failed,
        )
    return written


def _load_and_name_flush_group(load: Callable[[Any, Any], Any], view: Any, request: Any) -> Any:
    """The mount's restore (``load``), then, for a view whose turns may be
    deferred, the name of its tab's flush group, in the same sync hop: a
    deferred turn joins it later without one (#4164 item 1)."""
    restored = load(view, request)
    from djust._internal.state.save_policy import holder_claims

    if holder_claims(view):
        from djust._internal.state.state_flush_request import flush_group

        try:
            view.__dict__["_djust_flush_group"] = flush_group(view, request) or ""
        except Exception:  # noqa: BLE001 — named later, in the join's own hop
            logger.debug("djust: the tab's state flush group was not named at the mount")
    return restored


def _save_session_writes(view: Any) -> None:
    """Store what the turn's handler wrote to ``request.session`` when the
    view's own state could not be saved (over its limit, option A): the
    refusal left the session dict untouched apart from those writes."""
    from djust._internal.state.session_merge import save_session_writes

    request = getattr(view, "_djust_event_request", None)
    save_session_writes(getattr(request, "session", None))


def _save_session_writes_unless(view: Any, released: Callable[[], bool]) -> None:
    """:func:`_save_session_writes`, unless the work no longer belongs to the
    live view (#4211). The check and the save are one thread step, so a
    teardown run in that executor cannot fall between them."""
    if released():
        return
    _save_session_writes(view)


class _WorkReleased(Exception):
    """A background result's save found, as its first step, that the work no
    longer belongs to the live view (#4211): nothing was written."""


def _unless_released(
    save: Callable[[], None], released: Optional[Callable[[], bool]]
) -> Callable[[], None]:
    """``save``, preceded IN ITS OWN THREAD STEP by the ``released`` check, so
    a teardown that lands while the save waits for its thread (unbounded on
    the WebSocket) cannot fall between the check and the write (#4211)."""
    if released is None:
        return save

    def run() -> None:
        if released():
            raise _WorkReleased
        save()

    return run


def _turn_session(view: Any) -> Any:
    """The session a turn's handlers write through ``self.request.session``:
    the view's authorized turn request."""
    request = getattr(view, "_djust_event_request", None)
    return getattr(request, "session", None)


def _store_session_writes_sync(session: Any, source: str) -> None:
    from django.contrib.sessions.backends.base import UpdateError

    from djust._internal.state.session_merge import save_session_writes
    from djust.state_store import StateSuperseded

    try:
        save_session_writes(session)
    except (LateSaveDropped, StateSuperseded):
        # The tab restored elsewhere while the turn ran: nothing more is written.
        logger.debug("Session writes of a %s turn dropped: the session moved on", source)
    except UpdateError:
        # Django's db store raises UpdateError for ANY database error on the
        # update, not only for a deleted row (#4274). Only a row that is really
        # gone is a logout, dropped quietly; anything else is a storage error.
        if _session_row_gone(session):
            logger.debug("Session writes of a %s turn dropped: the session moved on", source)
        else:
            logger.warning("Session writes of a %s turn were not stored", source)
    except Exception:  # noqa: BLE001 — storage errors can carry server-only values
        logger.warning("Session writes of a %s turn were not stored", source)


def _session_row_gone(session: Any) -> bool:
    """Whether ``session``'s stored row no longer exists (a logout deleted it).
    False when that cannot be told: a failed check is a storage error too."""
    try:
        return not type(session)().exists(session.session_key)
    except Exception as exc:  # noqa: BLE001 — the store did not answer: not a logout
        # The type only: a storage error can carry server-only values.
        logger.debug("Could not tell whether the session row still exists (%s)", type(exc).__name__)
        return False


async def store_turn_session_writes(view: Any, source: str = "event") -> None:
    """Store what a turn's hooks wrote to ``request.session`` (#4162, #4168).

    For a turn that has no commit of its own: a tick, push or ``db_notify``
    turn that renders nothing.
    Merged with what other requests stored meanwhile. Costs nothing, not even
    a thread hop, when the session is untracked or nothing but djust's own
    keys changed. Never raises.
    """
    from djust._internal.state.session_merge import TrackedSessionData

    session = _turn_session(view)
    data = getattr(session, "_session_cache", None)
    if type(data) is not TrackedSessionData or not data.has_foreign_changes():
        return
    if not getattr(session, "session_key", None):
        # A socket mounted without a session cookie (an anonymous view):
        # saving would create a session row whose key no browser ever
        # receives, one orphan per socket (#4168 review N5). The writes stay
        # on the socket's session object only.
        return
    await sync_to_async(_store_session_writes_sync)(session, source)


def _is_refusal(exc: BaseException) -> bool:
    """Whether a flush's authorization failed because the turn is refused (the
    session logged out or rotated, the identity changed, permission revoked),
    not because storage did not answer: only a refusal drops the unsaved
    change."""
    from django.core.exceptions import PermissionDenied

    from djust._internal.exposure.core import ExposureError

    return isinstance(exc, (ExposureError, PermissionDenied, LateSaveDropped))


def _state_jitter() -> float:
    """The share of the interval a flush timer waits: 0.75 to 1.0, so a
    broadcast that dirties many connections at once does not flush them at
    once, and the interval stays an upper bound."""
    return 0.75 + 0.25 * (int.from_bytes(os.urandom(2), "big") / 65535.0)


#: Consecutive deferred saves after which a deferral is reported as the terminal
#: reload error, as before #3200: storage is not recovering (review I-a).
_EXPLICIT_MAX_DEFERRALS = 3


def _drop_processor_replay(view: Any) -> None:
    """End of the page render that follows a refused scoped component render:
    the processor outputs the check recorded for it are dropped, used or not,
    so they cannot be taken by a later turn (#3996)."""
    from djust.mixins.context import PROCESSOR_REPLAY_ATTR

    storage = getattr(view, "__dict__", None)
    if storage is not None:
        storage.pop(PROCESSOR_REPLAY_ATTR, None)


def _mints_no_client_snapshot(view: Any) -> bool:
    """True when ``snapshot_codec`` would return None for *view*: an explicit
    view whose contract compiles and declares no ``persist="client"`` field.

    Anything else (an unreadable policy, a contract that does not compile) is
    False, so the caller takes the path that reports it.
    """
    from djust._internal.exposure.core import ExposureContract

    try:
        policy = getattr(view, "exposure_policy", None)
        if type(policy) is not str or policy != "explicit":
            return False
        fields = ExposureContract.from_view_class(type(view)).fields
        return not any(field.persist == "client" for field in fields.values())
    except Exception:  # noqa: BLE001 — the checked path raises and reports it
        return False


async def _run_explicit_save(
    owner: Any, save: Callable[[], None], *, deadline: Optional[float] = None
) -> None:
    """Run one explicit save in ONE Django-thread hop, timed from when it starts.

    The old shape made two or three ``sync_to_async`` hops inside a single
    ``asyncio.wait_for``. With the default single sync thread, those hops queue
    behind every other session's handlers and renders, so under load the
    150 ms budget was spent waiting for the thread, not on storage (#3200).

    Here the whole save (binding check, projection, write) is one sync
    callable, and the deadline starts only when the thread begins running it.
    The queue wait is not bounded here; it is the same wait the turn's handler
    and render hops already accept on that thread.

    Saves are ORDERED per ``owner`` (the runtime). A save that outran its
    deadline is still running; the next save waits for it, within its own
    deadline, before starting. Without that, a turn whose request runs on
    another thread (SSE, the pooled executor) could be acknowledged and then
    overwritten by the older save landing late. If the previous save is still
    running at the deadline, this save does not start and is deferred too.

    ``deadline`` overrides the configured bound; the catch-up turn passes the
    10 s cap, since nobody waits on its save interactively.

    Raises :class:`ExplicitSaveDeferred` when the deadline passes, and
    re-raises whatever ``save`` raised otherwise.
    """
    if deadline is None:
        deadline = explicit_state_save_timeout()
    previous = getattr(owner, "_explicit_save_pending", None)
    if previous is not None and not previous.done():
        try:
            await _await_save(previous, deadline)
        except asyncio.TimeoutError:
            if not previous.done():
                behind = ExplicitSaveDeferred("Previous explicit save still running")
                behind.waited = deadline
                raise behind from None
        except Exception:  # noqa: BLE001 — its failure is logged by its own callback
            logger.debug("Previous explicit save failed; this save writes current values")

    loop = asyncio.get_running_loop()
    started: "asyncio.Future[None]" = loop.create_future()

    work: "Optional[asyncio.Future[None]]" = None

    def mark_started() -> None:
        if work is not None:
            _save_started_at[work] = loop.time()
        if not started.done():
            started.set_result(None)

    def run() -> None:
        loop.call_soon_threadsafe(mark_started)
        save()

    # Only a request-scoped save waits for a pool thread with a bound (#3212
    # review B2): the pool is shared by every SSE session. A WebSocket save
    # keeps the unbounded wait described above (#3229 re-review R1).
    start_bound = _SAVE_START_TIMEOUT_S if _in_request_scoped_executor() else None
    work = _spawn_save(run)
    owner._explicit_save_pending = work
    waited: Optional[float] = None
    try:
        # Bounded for a request-scoped save: queued past the bound (every pool
        # thread busy), it is deferred rather than holding the turn. It still
        # runs when a thread frees, and the runtime's next save waits for it.
        await asyncio.wait(
            {started, work}, timeout=start_bound, return_when=asyncio.FIRST_COMPLETED
        )
        if not started.done() and not work.done():
            raise asyncio.TimeoutError
        waited = deadline
        await _await_save(work, deadline)
    except asyncio.TimeoutError:
        if work.done():
            raise  # the save's own TimeoutError (a backend timeout): a failure
        work.add_done_callback(_log_unobserved_save_failure)
        deferred = ExplicitSaveDeferred("Explicit state save exceeded its storage deadline")
        deferred.work = work
        deferred.waited = waited
        raise deferred from None
    except asyncio.CancelledError:
        # The turn was cancelled (socket closed) while the save runs on.
        work.add_done_callback(_log_unobserved_save_failure)
        raise


#: Marks a deferred root save that never started (``ExplicitSaveDeferred.work``
#: is None): its values are on the view only (#4095).
_SAVE_NEVER_STARTED = object()


def _discard_turn_effects(view: Any) -> None:
    """Drop what a refused turn's handler queued for after its turn (#4095).

    The queues the turn-end drain (``ViewRuntime._flush_all_pending``) and the
    background dispatch read: dropped, not sent, because the turn's state was
    refused. Stream operations stay: they are applied by the next render, and
    the restore asks for full HTML.
    """
    tasks = getattr(view, "_async_tasks", None)
    if tasks:
        view._async_tasks = {}
    for drain in ("_drain_outbound", "_drain_deferred"):
        method = getattr(view, drain, None)
        if callable(method):
            method()


def _abandon_failed_turn(view: Any, started: float) -> None:
    """Drop what a handler queued before it raised.

    Otherwise its redirect, push events and background work go out with the user's
    next, unrelated event. An upload it was reading when it raised goes back to its
    slot, so the user can try again. ``started`` is when the handler was called
    (``time.perf_counter()``).
    """
    manager = getattr(view, "_upload_manager", None)
    if manager is not None:
        manager.restore_unfinished_entry(started)
    _discard_turn_effects(view)


async def apply_restored_state(
    view: Any, restored: Dict[str, Any], request: Any, *, run_hook: bool = True
) -> None:
    """Put validated declared state back on ``view``, then let it reconcile.

    The one runtime restore (#4095): the reconnect mount and the over-limit
    rollback both apply stored values this way, so they cannot drift. The
    values come from the explicit codecs, JSON primitives only, never tagged,
    so there is nothing to decode. ``handle_restore(request)`` then runs, as it
    does after every restore (#3989): the values came back after the view's
    other state was set, so the view rebuilds what it derives from them (rows
    read for a restored id, a "running" flag whose work did not survive).
    ``run_hook=False`` leaves the hook to the caller: the mount runs it later,
    after ``handle_params()`` and the object-permission check, the point every
    transport runs it at (#4088). Exceptions propagate; each caller answers
    them its own way.
    """
    from djust._internal.state.component_state import apply_declared_state

    # Fields, then interactive components' records (#4046), as the HTTP
    # fallback applies them.
    apply_declared_state(view, restored)
    if run_hook:
        handle_restore = getattr(view, "handle_restore", None)
        if callable(handle_restore):
            await call_hook(handle_restore, request)


def _diagnostics_policy_allows(owner: Any) -> bool:
    """See ``_exposure_diagnostics.diagnostics_policy_allows``."""
    from djust._internal.exposure.diagnostics import diagnostics_policy_allows

    return diagnostics_policy_allows(owner)


def _mount_tenant_scope(method: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """Restore mount-local tenant/diagnostic scopes on failure and early return."""

    @wraps(method)
    async def scoped(*args: Any, **kwargs: Any) -> None:
        from djust._internal.exposure.diagnostics import diagnostic_scope

        with diagnostic_scope(), _tenant_context(None):
            await method(*args, **kwargs)

    return scoped


def _unmount_on_failure(method: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """Leave nothing mounted when a mount step raises after admission.

    The steps most likely to raise (``mount()``, ``handle_params()``,
    ``connected()``, the render) end through ``_fail_mount``; any other step
    after ``on_view_mounted`` (the state restore, the route binding, the
    baselines, the post-render hooks) raised out with the view still on the
    runtime, in its groups and in presence. The exception still propagates,
    so its error frame is unchanged. A mount cancelled by a client
    disconnect (``CancelledError``) is undone the same way (#3885): the
    view's tick, channel-layer groups and presence do not outlive it."""

    @wraps(method)
    async def guarded(runtime: Any, *args: Any, **kwargs: Any) -> None:
        runtime._admitted_mount_view = None
        try:
            await method(runtime, *args, **kwargs)
        except BaseException:
            view = runtime._admitted_mount_view
            if view is not None and runtime.view_instance is view:
                await runtime._on_mount_failed(view)
                runtime.view_instance = None
                runtime._explicit_mount_binding = None
                await __import__(
                    "djust._internal.transport.component_scope", fromlist=["_release_failed_view"]
                )._release_failed_view(view)
            raise
        finally:
            runtime._admitted_mount_view = None

    return guarded


class _TurnLockBusy(Exception):
    """A server turn's locks stayed held past its bounded wait (db_notify, #3885)."""


def _runtime_diagnostic_scope(
    method: Callable[..., Awaitable[None]],
) -> Callable[..., Awaitable[None]]:
    """Keep a mounted owner's diagnostic restriction across one runtime turn."""

    @wraps(method)
    async def scoped(runtime: Any, *args: Any, **kwargs: Any) -> None:
        from djust._internal.exposure.diagnostics import diagnostic_scope, watch_diagnostic_owner

        with diagnostic_scope():
            watch_diagnostic_owner(runtime, "view_instance")
            await method(runtime, *args, **kwargs)

    return scoped


def _tenant_context(tenant: Any) -> ContextManager[Any]:
    """Bind *tenant* as the current tenant for a runtime dispatch (Finding #6).

    The runtime drives the SSE mount/event/url-change path and the WS
    url-change path. ``TenantMiddleware`` only binds the tenant on the HTTP
    path, so without this the tenant-scoped managers see ``None`` here and
    (fail-closed) return empty querysets. Lazily imports the canonical
    ``tenant_context`` and falls back to a no-op when tenants is unavailable.
    """
    try:
        from djust.tenants.middleware import tenant_context

        return tenant_context(tenant)
    except Exception:  # noqa: BLE001 — tenants is optional; never break the live path
        from contextlib import nullcontext

        return nullcontext()


# The tenant *bind* step (set_current_tenant) for the mount path is now
# single-sourced in djust.auth.core._bind_current_tenant, invoked by the shared
# run_pre_mount_auth sequence; the runtime no longer carries its own copy. The
# per-event / url-change re-bind still uses the _tenant_context manager above.


def take_consumer_view_groups(consumer: Any) -> List[str]:
    """Hand over the channel-layer groups the consumer's current view joined.

    Its server-push view group, presence and presence-scope groups, db_notify
    groups and scoped server-push groups, as group names. The consumer's group
    attributes are reset, so they describe the next mounted view only, but no
    group is left: the caller either leaves them
    (:func:`leave_consumer_view_groups`) or keeps them on record for the view
    they belong to.
    """
    groups: List[str] = []
    from djust.presence import presence_groups_of

    groups.extend(presence_groups_of(consumer))
    consumer._presence_groups = set()
    consumer._presence_group = None
    for attr in ("_view_group", "_presence_scope_group"):
        group = getattr(consumer, attr, None)
        if isinstance(group, str) and group:
            groups.append(group)
            setattr(consumer, attr, None)
    channels = getattr(consumer, "_db_notify_channels", None)
    if isinstance(channels, set) and channels:
        groups.extend(f"djust_db_notify_{ch}" for ch in channels)
        consumer._db_notify_channels = set()
    scoped = getattr(consumer, "_push_scope_groups", None)
    if isinstance(scoped, dict) and scoped:
        groups.extend(scoped.values())
        consumer._push_scope_groups = {}
    return groups


def view_groups_of(consumer: Any) -> set:
    """The channel-layer groups the consumer's current view has joined, as names.

    What :func:`take_consumer_view_groups` hands over, read without forgetting
    it: a channel-layer message addressed to one of these groups is for this
    view (#3252).
    """
    groups: set = set()
    from djust.presence import presence_groups_of

    groups.update(presence_groups_of(consumer))
    for attr in ("_view_group", "_presence_scope_group"):
        group = getattr(consumer, attr, None)
        if isinstance(group, str) and group:
            groups.add(group)
    channels = getattr(consumer, "_db_notify_channels", None)
    if isinstance(channels, set):
        groups.update(f"djust_db_notify_{ch}" for ch in channels)
    scoped = getattr(consumer, "_push_scope_groups", None)
    if isinstance(scoped, dict):
        groups.update(scoped.values())
    return groups


def _groups_of_other_views(consumer: Any) -> set:
    """The groups the other mounted views of ``consumer``'s socket have joined."""
    socket = getattr(consumer, "_slot_consumer", consumer)
    view_consumers = getattr(socket, "_view_consumers", None)
    if not callable(view_consumers):
        return set()
    others = view_consumers()
    if not isinstance(others, list):
        return set()
    kept: set = set()
    for other in others:
        if other is not consumer:
            kept |= view_groups_of(other)
    return kept


async def leave_consumer_view_groups(consumer: Any, groups: Any = None) -> None:
    """Leave every channel-layer group the consumer's current view joined.

    Used when a mount is refused after it joined, and when a mounted view is
    replaced by ``live_redirect`` or a second ``mount`` / ``mount_batch`` frame
    (#3245). ``groups`` adds names to leave as well (the groups a
    ``mount_batch`` sibling joined). Resets the consumer's group attributes so
    ``disconnect`` does not discard them a second time. Discard failures are
    logged, never raised.
    """
    names = take_consumer_view_groups(consumer)
    for group in groups or ():
        if group not in names:
            names.append(group)
    channel_layer = getattr(consumer, "channel_layer", None)
    if channel_layer is None:
        return
    # Group membership belongs to the socket's channel, not to a view: two views
    # of one class, on one db_notify channel or tracking one presence key joined
    # the same group. Leaving it for one would silence the other, so a group a
    # remaining view still names stays joined (#3252 review I1).
    kept = _groups_of_other_views(consumer)
    for group in names:
        if group in kept:
            continue
        try:
            await channel_layer.group_discard(group, consumer.channel_name)
        except Exception as e:  # noqa: BLE001
            logger.warning("Error leaving channel group %s: %s", group, e)


async def join_view_push_group(member: Any, view: Any) -> None:
    """Join ``member`` to the server-push group of ``view``'s class.

    ``member`` is what holds a channel on the channel layer: the WebSocket
    consumer, or an SSE view's :class:`~djust._sse_channels.SSEChannelMember`
    (#3885). The group name is keyed on the dotted path the mount frame named
    (``_djust_mount_view_path``), byte-for-byte the string a publisher's
    ``push_to_view("app.MyView")`` mangles, and it is recorded on ``member``
    as ``_view_path`` / ``_view_group`` so :func:`leave_consumer_view_groups`
    and the scoped-push sync (``push.sync_push_scope_groups``) find it.
    """
    from djust.push import view_group_name

    dotted = getattr(view, "_djust_mount_view_path", None) or ""
    member._view_path = dotted
    member._view_group = view_group_name(dotted)
    await member.channel_layer.group_add(member._view_group, member.channel_name)


async def join_listen_channels(member: Any, view: Any) -> None:
    """Join the ``djust_db_notify_<channel>`` group for every channel the
    view listens on that ``member`` has not joined yet (#2962).

    ``NotificationMixin.listen()`` only records the channel and starts the
    process listener; the group join is transport work, the same for the
    WebSocket consumer and an SSE view's channel member (#3885). It is
    idempotent (already-joined channels are skipped), so it is safe to call
    after mount() and after every turn. A join failure is logged and the
    channel is retried on the next call.
    """
    listen_channels = getattr(view, "_listen_channels", None)
    if not listen_channels:
        return
    joined = getattr(member, "_db_notify_channels", None)
    if not isinstance(joined, set):
        joined = set()
        member._db_notify_channels = joined
    for ch in sorted(set(listen_channels) - joined):
        try:
            await member.channel_layer.group_add(f"djust_db_notify_{ch}", member.channel_name)
            joined.add(ch)
        except Exception as e:  # noqa: BLE001
            logger.warning("Error joining db_notify group for %s: %s", ch, e)


def maybe_start_tick_task(consumer: Any, view_class: Any) -> bool:
    """Start the periodic tick task for ``view_class`` if it opted in.

    A view opts in by setting ``tick_every`` AND overriding ``handle_tick``
    — the base implementation is a no-op, so starting a loop for it would burn
    a task per connection to render nothing.

    Extracted from the mount hook so a test can assert "mount starts the tick
    task" against THIS function rather than re-implementing the condition
    (#2124). A test that duplicates the rule passes even when the runtime stops
    applying it, which is the decorative-pin failure mode (#1859).

    Returns whether a task was started.
    """
    tick_every = getattr(view_class, "tick_every", None)
    if not tick_every:
        return False

    from djust.live_view import LiveView as _LV

    if view_class.handle_tick is _LV.handle_tick:
        return False

    consumer._tick_task = asyncio.create_task(consumer._run_tick(tick_every))
    # The view this task ticks for, so a failed mount stops only its own task
    # (#3027). The runtime holds the mounting view when this runs.
    runtime = getattr(consumer, "_runtime", None)
    if runtime is None:
        from djust.runtime import ViewRuntime

        if isinstance(consumer, ViewRuntime):
            # SSE has no consumer: the runtime owns the tick (#3809).
            runtime = consumer
    try:
        consumer._tick_task._djust_tick_view = getattr(runtime, "view_instance", None)
    except AttributeError:
        # A custom task factory whose tasks take no new attributes: the
        # failed-mount hook then cancels whatever tick the consumer holds.
        pass
    return True


_DOCUMENT_HEAD_RE = re.compile(r"<head\b[^>]*>(.*?)</head\s*>", re.IGNORECASE | re.DOTALL)
_DOCUMENT_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)


def _head_title_inner(markup: Optional[str]) -> Optional[str]:
    """The raw inner text of the ``<title>`` inside ``markup``'s ``<head>``.

    Only the ``<head>`` is searched, so an SVG ``<title>`` in the body never
    counts."""
    if not markup:
        return None
    head = _DOCUMENT_HEAD_RE.search(markup)
    if head is None:
        return None
    match = _DOCUMENT_TITLE_RE.search(head.group(1))
    return None if match is None else match.group(1)


def document_title(html: Optional[str]) -> Optional[str]:
    """The text of the ``<title>`` inside rendered ``html``'s ``<head>``.

    Entities are decoded (the client assigns ``document.title``, a text sink)
    and whitespace is collapsed the way the browser does for a title.
    """
    inner = _head_title_inner(html)
    if inner is None:
        return None
    import html as html_lib

    text = " ".join(html_lib.unescape(inner).split())
    return text or None


def _view_document_source(view: Any) -> Optional[str]:
    """The view's page template source with inheritance flattened, or None."""
    inline = getattr(view, "template", None)
    if inline:
        return str(inline)
    template_name = getattr(view, "template_name", None)
    if not template_name:
        return None
    return template_source(template_name)


def template_source(template_name: str) -> str:
    """The source of ``template_name`` with inheritance flattened."""
    from django.template import loader

    source = loader.get_template(template_name).template.source
    if "{% extends" in source or "{%extends" in source:
        from djust._rust import resolve_template_inheritance
        from djust.utils import get_template_dirs

        return str(resolve_template_inheritance(template_name, get_template_dirs()))
    return str(source)


def _queued_title(view: Any) -> bool:
    """Whether ``view`` has a ``page_title`` command waiting to be sent."""
    pending = getattr(view, "_pending", None)
    if not callable(pending):
        return False
    return any(cmd.get("action") == "title" for cmd in pending("page_metadata"))


def navigation_title_variables(view: Any) -> Tuple[str, ...]:
    """The variable names ``navigation_title`` would read for ``view``'s ``<title>``.

    Empty when the title has none, when the template has no ``<head><title>`` and
    when anything fails (the title is then left alone, as ``navigation_title``
    leaves it). A ``static_render`` view uses this to keep exactly those values of
    its last render when it drops the rest (#3626). Never raises.
    """
    try:
        inner = _head_title_inner(_view_document_source(view))
        if inner is None or "block.super" in inner or "{" not in inner:
            return ()
        from djust._rust import extract_template_variables

        return tuple(extract_template_variables(inner))
    except Exception:  # noqa: BLE001 — losing the title is the fallback, not an error
        return ()


def _title_value(value: Any) -> Any:
    """A view value for the ``<title>`` render: its serialized dict, or with
    ``state_models_as_handles`` on (#3936) a floored handle for a model, so the
    title reads a model as the page body does (plain text, as the overlay's
    handles are). A floor that raises falls back to the dict (fail closed)."""
    from djust.mixins.context import _state_model_values
    from djust.serialization import (
        _overlay_plain_text_handles,
        _protect_sidecar_tree,
        normalize_django_value,
    )

    if _state_model_values({"v": value}):
        try:
            return _overlay_plain_text_handles(_protect_sidecar_tree(value, 0, {}, set()), {})
        except Exception:  # noqa: BLE001 -- fail closed: the dict
            pass
    return normalize_django_value(value)


def navigation_title(view: Any) -> Optional[str]:
    """The ``<title>`` the destination page would have on a full load (#3036).

    ``live_redirect`` mounts the destination view and swaps only its
    ``dj-root``, so the tab kept the previous page's title unless the view set
    ``page_title``. This renders just the ``<title>`` element of the view's
    page template (``{% block title %}`` included) with the values the mount
    render just used, instead of rendering the whole page shell, which could
    run ``{% live_render %}`` and other tags with side effects.

    Conservative by design: returns ``None`` (the title is left alone, as it
    was before) when the template has no ``<head><title>``, when the title
    reads ``block.super`` in an expression (flattened inheritance has no value for it),
    when a variable it reads is not a value the view holds, or when anything
    fails. Never raises.
    """
    try:
        inner = _head_title_inner(_view_document_source(view))
        if inner is None or "block.super" in inner:
            return None
        if "{" not in inner:
            return document_title(f"<head><title>{inner}</title></head>")
        from djust._rust import extract_template_variables, render_template

        immutables = getattr(view, "_prev_context_immutables", None) or {}
        context: Dict[str, Any] = {}
        for name in extract_template_variables(inner):
            if name in immutables:
                context[name] = immutables[name]
            elif not name.startswith("_") and name in getattr(view, "__dict__", {}):
                value = view.__dict__[name]
                if callable(value):
                    return None
                context[name] = _title_value(value)
            else:
                return None
        rendered = render_template(inner, context)
        return document_title(f"<head><title>{rendered}</title></head>")
    except Exception as exc:  # noqa: BLE001 — a title must never break navigation
        from djust._internal.exposure.diagnostics import log_failure_for

        # The title renders view values; its error text can carry them (ADR-038).
        log_failure_for(
            logger,
            (view,),
            exc,
            "navigation title unavailable for %s",
            type(view).__name__,
            level="debug",
            traceback=True,
        )
        return None


# ------------------------------------------------------------------ #
# Transport Protocol + adapters
# ------------------------------------------------------------------ #
