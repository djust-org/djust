"""Live queries: a view with ``live_queries = True`` renders again when its tables are written.

djust already records, per view, which tables its renders read
(:mod:`djust._held_rows`). This module is the other half: it notices every write
any code in the project commits, and refreshes the live views that read those
tables, in this process and in the others. Off unless ``DJUST_CONFIG["live_queries"]`` is
true, and then only for views that ask for it.

The path of one write:

1. **Noticed.** The execute wrapper of ``_held_rows`` hands every write statement
   to :func:`note_write`, whoever ran it: a view, an HTTP request, a task, a
   management command. It is reported after its transaction commits, and never if
   that rolls back.
2. **Batched.** One daemon thread per process (:class:`_Dispatcher`) collects what
   was written for :data:`_BATCH_S`, so a loop of a thousand saves is a handful of
   batches and the writer only adds to a set.
3. **Carried.** The batch goes to this process's live views, and over the channel
   layer to one listener per other process (:class:`_Listener`), which does the
   same there. It carries table names and nothing else.
4. **Matched.** A view wakes when the tables meet its read set. A read set that is
   UNKNOWN wakes on every write, and a write to UNKNOWN tables wakes every view:
   the rule of ``_held_rows``, which refreshes too much rather than too little. A
   view that names its tables (``live_queries = [Order]``) wakes for those and no others.
5. **Refreshed.** The view runs an ordinary server-push turn (``_on_live_change``):
   authorized afresh, under the render lock, after the user's own events, sending
   only what changed. At most one per ``live_queries_interval`` seconds and view, and at
   most :data:`_CONCURRENT_REFRESHES` at once per event loop.

A write that lands between a view's first read and its registration is in
:data:`_recent`, which registration consults, so it is not lost.

Not seen: writes by the database itself (triggers, cascades it runs) and by
programs that do not run this Django project.
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import logging
import os
import re
import threading
import time
import uuid
import weakref
from typing import Any, Deque, Dict, FrozenSet, List, NamedTuple, Optional, Tuple


logger = logging.getLogger("djust._live_queries")

#: The ``DJUST_CONFIG`` key that turns live queries on.
CONFIG_KEY = "live_queries"
#: The channel-layer group with one member per process that shows live views.
GROUP = "djust_live_queries"
#: Seconds a batch stays open after its first write.
_BATCH_S = 0.01
#: Seconds of batches kept for a view that registers after it read.
_RECENT_S = 60.0
_RECENT_LIMIT = 512
#: Refreshes running at once on one event loop: a popular table must not keep user
#: events waiting behind every page that shows it.
_CONCURRENT_REFRESHES = 4
#: A listener renews its group membership well inside ``channels_redis``' one-day expiry.
_RENEW_S = 3600.0
_RETRY_S = 1.0

#: This process, in the messages it sends: a listener ignores its own.
_process_token = uuid.uuid4().hex

#: ``django.contrib.auth.user_logged_in`` writes this on every login. A page that
#: shows the user's name reads that table, and must not refresh for it.
_LAST_LOGIN = re.compile(
    r'\s*UPDATE\s+["`]\w+["`]\s+SET\s+["`]last_login["`]\s*=\s*[^,]+?\s+WHERE\s'
)


class Change(NamedTuple):
    """What one or more committed writes touched."""

    tables: FrozenSet[str]
    #: A write whose table is UNKNOWN was among them.
    unknown: bool = False
    #: Tables written only by one view's own turn, which renders them itself.
    own: Tuple[Tuple[str, Any], ...] = ()
    #: Writes may have been missed (the listener was away): every live view reads
    #: again, one that names its tables too. ``unknown`` alone does not reach those.
    missed: bool = False


# ---------------------------------------------------------------------------
# On or off
# ---------------------------------------------------------------------------

_enabled: Optional[bool] = None


def enabled() -> bool:
    """Whether this process reports its writes and refreshes its live views."""
    global _enabled
    if _enabled is None:
        from djust.config import get_djust_config

        _enabled = bool(get_djust_config().get(CONFIG_KEY, False))
    return _enabled


def _setting_changed(setting: str = "", **_kwargs: Any) -> None:
    global _enabled
    if setting == "DJUST_CONFIG":
        _enabled = None


def connect_settings() -> None:
    """Follow ``override_settings`` (``ready()``)."""
    from django.core.signals import setting_changed

    setting_changed.connect(_setting_changed, dispatch_uid="djust_live_queries_settings")


def _is_live(view: Any) -> bool:
    declared = getattr(view, "live_queries", False)
    return declared is not False and declared is not None


def live_nodes(view: Any) -> List[Any]:
    """The views of ``view``'s page that set ``live_queries``: itself or an embedded one."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    return [node for node in _held_rows._tree(view) if _is_live(node)]


def live_tables(view: Any) -> Optional[Tuple[bool, FrozenSet[str]]]:
    """What the views of the page ask for: ``None`` (not live), ``(False, {})`` for the
    tables the page reads, or ``(True, tables)`` when every live view names its own.

    The page is one unit, as it is for the writes of its own turns: a refresh
    is a turn of the page's view, whichever embedded view asked for it.
    """
    from djust._internal.state import held_rows as _held_rows  # imports this module

    nodes = live_nodes(view)
    if not nodes:
        return None
    named: set = set()
    for node in nodes:
        declared = node.live_queries
        if declared is True:
            return False, frozenset()
        if isinstance(declared, str) or hasattr(declared, "_meta"):
            declared = (declared,)
        named |= _held_rows.named_tables(tuple(declared)) or frozenset()
    return True, frozenset(named)


# ---------------------------------------------------------------------------
# 1. Noticing a write
# ---------------------------------------------------------------------------


def note_write(connection: Any, sql: Any, tables: Optional[FrozenSet[str]]) -> None:
    """A write statement succeeded on ``connection``: report it once it commits.

    Called by the ``_held_rows`` recorder for every write, only while :func:`enabled`.
    Never raises: the statement has run, and its caller must get its result.
    """
    from djust._internal.state import held_rows as _held_rows  # imports this module

    try:
        if tables is not None:
            tables = tables - _held_rows.ignored_tables() - _framework_tables()
            if not tables:
                return
            if isinstance(sql, str) and _LAST_LOGIN.match(sql):
                return
        origin = _held_rows.current_writer()
        if not connection.in_atomic_block and connection.get_autocommit():
            _dispatcher.add(tables, origin)
            return
        hooks = connection.run_on_commit
        noted = getattr(connection, "_djust_live_noted", None)
        # Django replaces the hook list on commit and on any rollback, so what was noted is
        # valid for exactly as long as the list is the same object.
        if noted is None or noted[0] is not hooks:
            noted = connection._djust_live_noted = (hooks, set())
        key = (tables, origin, tuple(connection.savepoint_ids))
        if key in noted[1]:
            return
        noted[1].add(key)
        connection.on_commit(lambda: _dispatcher.add(tables, origin), robust=True)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        from djust._internal.exposure.diagnostics import log_failure

        log_failure(logger, exc, "Live queries: a write was not reported (%s)", type(exc).__name__)


_framework_tables_cache: Optional[FrozenSet[str]] = None


def _framework_tables() -> FrozenSet[str]:
    """djust's own tables (saved view state and the like): no page shows them."""
    global _framework_tables_cache
    if _framework_tables_cache is None:
        from django.apps import apps

        _framework_tables_cache = frozenset(
            model._meta.db_table.lower()
            for config in apps.get_app_configs()
            if config.name == "djust" or config.name.startswith("djust.")
            for model in config.get_models()
        )
    return _framework_tables_cache


# ---------------------------------------------------------------------------
# 2. Batching, and 3. carrying
# ---------------------------------------------------------------------------


class _Dispatcher:
    """The thread that turns writes into batches and hands them on."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._thread: Optional[threading.Thread] = None
        self._pid = 0
        #: ``table -> the one view that wrote it`` (a weakref), or ``None`` for anyone else.
        self._pending: Dict[Optional[str], Any] = {}

    def add(self, tables: Optional[FrozenSet[str]], origin: Any = None) -> None:
        """Tables were written (``None``: unknown ones) by ``origin``'s turn, or by anyone."""
        if self._pid != os.getpid():
            self._after_fork()
        with self._lock:
            for table in (None,) if tables is None else tables:
                if table in self._pending and self._pending[table] is not origin:
                    self._pending[table] = None
                else:
                    self._pending[table] = origin
            self._idle.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="djust-live-queries", daemon=True
                )
                self._thread.start()
            self._wake.set()

    def _after_fork(self) -> None:
        # A forked worker inherits the objects but not the thread, and possibly a held lock.
        global _process_token
        if self._pid:
            _process_token = uuid.uuid4().hex
            self._lock = threading.Lock()
            self._wake, self._idle = threading.Event(), threading.Event()
            self._idle.set()
            self._thread = None
            self._pending = {}
        self._pid = os.getpid()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()  # keeps the channel layer's connections between batches
        try:
            while True:
                self._wake.wait()
                time.sleep(_BATCH_S)
                with self._lock:
                    self._wake.clear()
                    pending, self._pending = self._pending, {}
                try:
                    self._hand_on(loop, pending)
                except Exception as exc:  # noqa: BLE001 - one bad batch must not end the thread
                    from djust._internal.exposure.diagnostics import log_failure

                    log_failure(
                        logger, exc, "Live queries: a batch was lost (%s)", type(exc).__name__
                    )
                with self._lock:
                    if not self._pending:
                        self._idle.set()
        finally:
            loop.close()

    @staticmethod
    def _hand_on(loop: asyncio.AbstractEventLoop, pending: Dict[Optional[str], Any]) -> None:
        change = Change(
            frozenset(table for table in pending if table is not None),
            None in pending,
            tuple(
                (table, origin)
                for table, origin in pending.items()
                if table is not None and origin is not None
            ),
        )
        deliver(change)
        layer = _shared_layer()
        if layer is not None:
            loop.run_until_complete(
                layer.group_send(
                    GROUP,
                    {
                        "type": "djust.live",
                        "process": _process_token,
                        "tables": sorted(change.tables),
                        "unknown": change.unknown,
                    },
                )
            )

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait until everything added so far has been handed on."""
        if self._thread is None or self._pid != os.getpid():
            return True
        return self._idle.wait(timeout)


_dispatcher = _Dispatcher()
#: A script or a task worker may exit right after its last write.
atexit.register(_dispatcher.flush)


def _shared_layer() -> Any:
    """The channel layer, if it reaches other processes."""
    from channels.layers import InMemoryChannelLayer, get_channel_layer

    layer = get_channel_layer()
    return None if layer is None or isinstance(layer, InMemoryChannelLayer) else layer


class _Listener:
    """This process's one member of :data:`GROUP`, on the loop that started it."""

    def __init__(self, layer: Any) -> None:
        self._layer = layer
        self.loop = asyncio.get_running_loop()
        self._task = self.loop.create_task(self._run())

    def alive(self) -> bool:
        return not self._task.done() and not self.loop.is_closed()

    async def _run(self) -> None:
        while True:
            renewal: Optional["asyncio.Task[None]"] = None
            try:
                # No prefix of our own: channels_redis has one receive lock per layer, and a
                # receiver waiting on another prefix starves every WebSocket of this process.
                channel = await self._layer.new_channel()
                await self._layer.group_add(GROUP, channel)
                renewal = self.loop.create_task(self._renew(channel))
                # Joining again after an outage: what was written meanwhile was sent to nobody.
                if _registered:
                    deliver(Change(frozenset(), unknown=True, missed=True))
                while True:
                    receive_message(await self._layer.receive(channel))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a layer outage must not end the listener
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "Live queries: channel layer failed (%s); retrying",
                    type(exc).__name__,
                    level="warning",
                )
                await asyncio.sleep(_RETRY_S)
            finally:
                if renewal is not None:
                    renewal.cancel()

    async def _renew(self, channel: str) -> None:
        while True:
            await asyncio.sleep(_RENEW_S)
            try:
                await self._layer.group_add(GROUP, channel)
            except Exception as exc:  # noqa: BLE001 - tried again in an hour, long before expiry
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "Live queries: renewing the group failed (%s)",
                    type(exc).__name__,
                    level="warning",
                )


_listener: Optional[_Listener] = None


def _ensure_listener() -> None:
    global _listener
    layer = _shared_layer()
    if layer is None:
        return
    with _registry_lock:
        if _listener is None or not _listener.alive():
            _listener = _Listener(layer)


def receive_message(message: Any) -> None:
    """A batch from another process. Its content is not trusted: names are compared, no more."""
    if not isinstance(message, dict) or message.get("process") == _process_token:
        return
    tables = message.get("tables")
    if not isinstance(tables, (list, tuple)):
        tables = ()
    deliver(
        Change(
            frozenset(table for table in tables if isinstance(table, str)),
            bool(message.get("unknown")),
        )
    )


# ---------------------------------------------------------------------------
# 4. Matching
# ---------------------------------------------------------------------------

#: ``id(view) -> _Live``: the live views this process shows.
_registered: Dict[int, "_Live"] = {}
#: ``(time, change)`` of the last batches, oldest first.
_recent: Deque[Tuple[float, Change]] = collections.deque()
_recent_dropped = [float("-inf")]
_registry_lock = threading.RLock()


def deliver(change: Change) -> None:
    """Wake this process's live views that ``change`` concerns. Any thread."""
    now = time.monotonic()
    with _registry_lock:
        _recent.append((now, change))
        while _recent and (len(_recent) > _RECENT_LIMIT or _recent[0][0] < now - _RECENT_S):
            _recent_dropped[0] = _recent.popleft()[0]
        entries = list(_registered.values())
    for entry in entries:
        entry.offer(change, now)


def _matches(view: Any, change: Change) -> Optional[Tuple[Optional[List[str]]]]:
    """``None``: nothing to do. Otherwise a 1-tuple of the tables to read again, or of
    ``None`` for everything the view holds."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    wanted = live_tables(view)
    if wanted is None:
        return None
    named, tables = wanted
    written = change.tables
    if change.own:
        # What this view's own turn wrote alone, that turn has rendered.
        written = written - {
            table for table, origin in change.own if (origin() if origin else None) is view
        }
    if named:
        hit = tables if change.missed else written & tables
        return (sorted(hit),) if hit else None
    if change.unknown:
        return (None,)
    if not written:
        return None
    reads, unknown = _held_rows.read_set(view, rows=False)
    if unknown:
        return (None,)
    hit = written & reads
    return (sorted(hit),) if hit else None


# ---------------------------------------------------------------------------
# 5. Refreshing
# ---------------------------------------------------------------------------

_slots: "weakref.WeakKeyDictionary[Any, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


class _Live:
    """One live view on the page of one connected client."""

    __slots__ = ("view", "target", "loop", "_tables", "_all", "_told", "_timer", "_next", "_task")

    def __init__(self, target: Any, view: Any) -> None:
        self.view = weakref.ref(view)
        self.target = weakref.ref(target)
        self.loop = asyncio.get_running_loop()
        # Written and read on ``loop`` only.
        self._tables: set = set()
        self._all = False
        #: When the last change it must show was handed on (``time.monotonic()``).
        self._told = 0.0
        self._timer: Any = None
        self._next = 0.0
        self._task: Any = None

    def current(self) -> Any:
        """The view, while its client still shows it."""
        view, target = self.view(), self.target()
        if view is None or target is None or _view_of(target) is not view:
            return None
        return view

    def offer(self, change: Change, at: float) -> None:
        """Any thread: wake the view if ``change``, handed on ``at``, concerns it."""
        view = self.view()
        if view is None or self.loop.is_closed():
            forget(self)
            return
        try:
            found = _matches(view, change)
        except Exception as exc:  # noqa: BLE001 - one view's bad ``live_queries`` must not stop the rest
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                exc,
                "Live queries: %s could not be matched (%s)",
                type(view).__name__,
                type(exc).__name__,
            )
            return
        if found is None:
            return
        try:
            self.loop.call_soon_threadsafe(self._schedule, found[0], at)
        except RuntimeError:  # the loop closed since
            forget(self)

    def _schedule(self, tables: Optional[List[str]], at: float) -> None:  # noqa: dead-method-allowed
        self._told = max(self._told, at)
        if tables is None:
            self._all = True
        else:
            self._tables.update(tables)
        if self._timer is None and self._task is None:
            self._timer = self.loop.call_at(max(self._next, self.loop.time()), self._start)

    def _start(self) -> None:
        self._timer = None
        self._task = self.loop.create_task(self._refresh())

    async def _refresh(self) -> None:
        try:
            slots = _slots.get(self.loop)
            if slots is None:
                slots = _slots[self.loop] = asyncio.Semaphore(_CONCURRENT_REFRESHES)
            async with slots:
                view, target = self.current(), self.target()
                if view is None:
                    forget(self)
                    return
                tables = None if self._all else sorted(self._tables)
                self._all, self._tables = False, set()
                self._next = self.loop.time() + _interval(view)
                await _push(target, tables, self._told)
        except Exception as exc:  # noqa: BLE001 - a background refresh has no caller to tell
            from djust._internal.exposure.diagnostics import log_failure

            log_failure(logger, exc, "Live queries: a refresh failed (%s)", type(exc).__name__)
        finally:
            self._task = None
            if (self._all or self._tables) and self._timer is None and not self.loop.is_closed():
                self._timer = self.loop.call_at(max(self._next, self.loop.time()), self._start)

    def cancel(self) -> None:
        """On ``loop``: drop a refresh that has not started. One that runs finishes."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._all, self._tables = False, set()


def _interval(view: Any) -> float:
    try:
        return max(0.0, float(getattr(view, "live_queries_interval", 0.5)))
    except (TypeError, ValueError):
        return 0.5


def _view_of(target: Any) -> Any:
    transport = getattr(target, "_transport", None)
    if transport is not None and callable(getattr(target, "deliver", None)):  # an SSE member
        return getattr(getattr(transport, "runtime", None), "view_instance", None)
    return getattr(target, "view_instance", None)


async def _push(target: Any, tables: Optional[List[str]], told: float) -> None:
    """One server-push turn on the client's own transport, for changes handed on by ``told``."""
    event = {
        "type": "server_push",
        "state": None,
        "handler": "_on_live_change",
        "payload": {"tables": tables},
        "group": None,
        "sender_channel": None,
    }
    from djust._internal.render import shared_render as _shared_render

    _shared_render.arrived(event, told)
    deliver_sse = getattr(target, "deliver", None)
    if callable(deliver_sse):
        await deliver_sse(event)
        return
    from channels.db import aclose_old_connections

    from djust.websocket import LiveViewConsumer

    await aclose_old_connections()  # Channels does this before each message it delivers
    push = getattr(type(target), "_server_push_to_view", LiveViewConsumer._server_push_to_view)
    await push(target, event)


def sync(target: Any, view: Any) -> None:
    """After a mount or a turn of ``view`` on ``target`` (a WebSocket consumer, a slot of
    one, or an SSE member), on its loop: register it if it is live, forget it if not."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    if view is None:
        return
    entry = _registered.get(id(view))
    if entry is not None and entry.view() is not view:
        entry = None
    if not enabled() or not live_nodes(view):
        if entry is not None:
            entry.cancel()
            forget(entry)
        return
    if entry is not None and entry.target() is target:
        return
    entry = _Live(target, view)
    with _registry_lock:
        _registered[id(view)] = entry
        missed = _missed_since(_held_rows.reading_since(view))
    _ensure_listener()
    for at, change in missed:
        entry.offer(change, at)


def _missed_since(since: Optional[float]) -> List[Tuple[float, Change]]:
    """The batches delivered after ``since``, when the view may already have read."""
    if since is None or since <= _recent_dropped[0]:
        return (
            [(time.monotonic(), Change(frozenset(), unknown=True, missed=True))] if _recent else []
        )
    return [(at, change) for at, change in _recent if at >= since]


def forget(entry: _Live) -> None:
    """Stop refreshing ``entry``'s view."""
    with _registry_lock:
        for key, held in list(_registered.items()):
            if held is entry:
                del _registered[key]


def leave(target: Any) -> None:
    """``target`` disconnected or left its view."""
    with _registry_lock:
        entries = [entry for entry in _registered.values() if entry.target() is target]
    for entry in entries:
        entry.cancel()
        forget(entry)
