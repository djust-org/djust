"""#3212 review (#3229) B1/B2/N3: the pool that runs request-scoped saves.

Saves made inside a request's executors (the SSE event POST) run on a pool
of long-lived threads, not on the request's own executor (#3212 item 1).

- **B1.** A long-lived thread gets no ``request_started``/``request_finished``,
  so each job is bracketed by ``close_old_connections()``, as the worker pool
  does (#3095). Otherwise ``CONN_MAX_AGE`` never applies and a connection
  broken under the thread stays broken for every later save.
- **B2.** One thread serialized every SSE save in the process, and a save's
  deadline starts only when it runs, so one hung store write stalled every
  other session. It is a pool now, and the wait for a thread is bounded too.
- **N3.** Saves are ordered per runtime. On SSE a navigation and a reconnect
  each build a new runtime, so the new one starts out ordered after the old
  one's still-running save (the single thread used to do that by accident).

The probes are the #3229 reviewer's.
"""

import asyncio
import threading
import uuid

import pytest
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.contrib.sessions.backends.db import SessionStore
from django.test import override_settings
from django.urls import path

from djust import LiveView, event_handler
from djust._internal.exposure import sessions as _exposure_sessions
from djust import runtime as runtime_module
from djust.decorators import state
from djust.sse import DjustSSEMessageView, DjustSSEStreamView, _sse_sessions
from djust.tests._frames import legacy_type
from djust.tests._worker_connections import close_new_worker_connections
from djust.tests.test_exposure_sse_resilience_3200 import BackgroundPage, _fresh_key, _request

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]

#: Releases a hung store after this long so a regression cannot hang the run. It is the
#: ONLY clock in the "does not stall other sessions" test, so it is generous: a runner
#: pause shorter than this must not be mistaken for B waiting on A (#3711).
VALVE_S = 15.0

urlpatterns = [path("bg/", BackgroundPage.as_view())]

VIEW = "djust.tests.test_exposure_sse_resilience_3200.BackgroundPage"


@pytest.fixture(autouse=True)
async def close_worker_connections(transactional_db):
    """``sync_to_async`` below opens ``default`` on asgiref's shared executor thread, and
    in-memory SQLite never closes it, so a later test's consumer dispatch trips pytest-django's
    "Database access not allowed" (#4214). Close what this file's tests opened."""
    async with close_new_worker_connections():
        yield


@pytest.fixture(autouse=True)
def staged(monkeypatch):
    monkeypatch.setattr(LiveView, "_validate_exposure_configuration", lambda self: None)
    with override_settings(
        ROOT_URLCONF=__name__,
        LIVEVIEW_ALLOWED_MODULES=["djust"],
        DEBUG=False,
        DJUST_EXPLICIT_STATE_SAVE_TIMEOUT=0.05,
    ):
        yield
    _sse_sessions.clear()


async def _start(key, sid=None):
    sid = sid or str(uuid.uuid4())
    request = await sync_to_async(_request)(
        "GET", f"/djust/sse/{sid}/", {"view": VIEW, "_djust_url": "/bg/"}, key
    )
    response = await DjustSSEStreamView().get(request, session_id=sid)
    assert response.status_code == 200
    session = _sse_sessions[sid]
    while not session.queue.empty():
        session.queue.get_nowait()
    return session


async def _post(session, key, body=None):
    request = await sync_to_async(_request)(
        "POST",
        f"/djust/sse/{session.session_id}/message/",
        body or {"type": "event", "event": "increment", "params": {}},
        key,
    )
    async with ThreadSensitiveContext():  # what Django's ASGI handler wraps
        return await DjustSSEMessageView().post(request, session_id=session.session_id)


@pytest.fixture(autouse=True)
async def settled_saves(monkeypatch):
    """Every save a test starts has finished before the database is flushed (#3241).

    A deferred save runs on after its turn, by design (#3212), and a deferred
    turn schedules a catch-up that saves again. Both outlive the test body
    here: ``hung_store`` releases its saves only at teardown. Left running,
    they write ``django_session`` on a pool thread while the transactional
    teardown flushes the shared in-memory database, and SQLite's shared cache
    answers "database table is locked". So this records each save and each
    catch-up, and awaits them all after the test's own fixtures have
    released them. It is set up first, so it is torn down after
    ``hung_store`` and before the database flush.
    """
    saves = []
    catch_ups = []
    spawn = runtime_module._spawn_save
    schedule = runtime_module.ViewRuntime._schedule_explicit_catch_up

    def recording_spawn(run):
        future = spawn(run)
        saves.append(future)
        return future

    def recording_schedule(self, view):
        schedule(self, view)
        if self._explicit_catch_up is not None:
            catch_ups.append(self._explicit_catch_up)

    monkeypatch.setattr("djust._internal.transport.save_executor._spawn_save", recording_spawn)
    monkeypatch.setattr(
        runtime_module.ViewRuntime, "_schedule_explicit_catch_up", recording_schedule
    )
    yield
    # A catch-up can start one more save, so settle until nothing new appears.
    settled = 0
    while settled < len(saves) + len(catch_ups):
        settled = len(saves) + len(catch_ups)
        await asyncio.wait_for(
            asyncio.gather(*catch_ups, *saves, return_exceptions=True), timeout=30
        )


@pytest.fixture
def hung_store(monkeypatch):
    """Saves of the given session keys block until released (a valve releases
    them after a few seconds so a regression cannot hang the run). Released
    saves finish before the flush: see ``settled_saves``."""
    release = threading.Event()
    blocked = set()
    original = SessionStore.save

    def save(self, *args, **kwargs):
        if self.session_key in blocked and not release.is_set():
            release.wait(timeout=30)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SessionStore, "save", save)
    valve = threading.Timer(VALVE_S, release.set)
    valve.start()
    yield blocked, release
    release.set()
    valve.cancel()


# ---- B2 ------------------------------------------------------------------


async def test_one_hung_store_write_does_not_stall_other_sessions(hung_store):
    blocked, release = hung_store
    key_a = await sync_to_async(_fresh_key)()
    key_b = await sync_to_async(_fresh_key)()
    a = await _start(key_a)
    b = await _start(key_b)
    blocked.add(key_a)

    assert (await _post(a, key_a)).status_code == 200  # deferred; its save holds a thread
    rb = await _post(b, key_b)
    released_first = release.is_set()

    assert rb.status_code == 200
    # An ordering, not a duration (#3711): B's event completed while A's store had
    # not answered. If B waited on A's save, the valve is what would release it, and
    # ``release`` would already be set here.
    assert not released_first, "B's event only finished after A's store answered"
    frames = [f for f in list(b.queue._queue) if f]
    assert not [f for f in frames if f.get("type") == "error"], frames


async def test_a_save_that_cannot_get_a_thread_is_deferred(monkeypatch):
    """Every thread busy: the turn is deferred at the start bound instead of
    waiting indefinitely, and the queued save still runs later, ordered."""
    one = runtime_module._SaveExecutor(max_workers=1, thread_name_prefix="test-3212-save")
    monkeypatch.setattr("djust._internal.transport.save_executor._save_executor", one)
    monkeypatch.setattr("djust._internal.transport.save_executor._SAVE_START_TIMEOUT_S", 0.2)
    gate = threading.Event()
    one.submit(gate.wait, 30)  # the only thread is busy
    ran = []

    class Owner:
        _explicit_save_pending = None

    owner = Owner()
    try:
        async with ThreadSensitiveContext():
            with pytest.raises(runtime_module.ExplicitSaveDeferred):
                await runtime_module._run_explicit_save(
                    owner, lambda: ran.append("first"), deadline=5.0
                )
        assert ran == []
        queued = owner._explicit_save_pending
    finally:
        gate.set()
    await asyncio.wait_for(queued, 5)
    assert ran == ["first"]
    one.shutdown()


# ---- B1 ------------------------------------------------------------------


def _single_save_thread(name):
    """One save thread, so consecutive jobs share a thread (and its connection)."""
    return runtime_module._SaveExecutor(max_workers=1, thread_name_prefix=name)


def _closable(connection):
    """SQLite ignores close() on the in-memory test database. Let this
    thread's wrapper close for real, as it would on Postgres: a new connection
    reattaches to the shared-cache database the test thread keeps open."""
    connection.is_in_memory_db = lambda: False


async def test_each_save_job_closes_old_connections():
    """``CONN_MAX_AGE=0`` means one connection per request. A save job gets the
    same treatment: its thread's connection does not outlive the job."""
    from django.db import connection

    loop = asyncio.get_running_loop()
    executor = _single_save_thread("test-3212-age")

    def touch():
        _closable(connection)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return connection.settings_dict["CONN_MAX_AGE"]

    try:
        max_age = await loop.run_in_executor(executor, touch)
        # A raw submit: what is left on the thread once the job's own
        # bracket has run, before the next job's opening close.
        leftover = await asyncio.wrap_future(
            runtime_module.ThreadPoolExecutor.submit(executor, lambda: connection.connection)
        )
    finally:
        executor.shutdown()
    assert max_age == 0
    assert leftover is None, "the thread kept its connection past the job"


async def test_a_broken_connection_does_not_outlive_its_job():
    """The server dropped the socket under a save thread (a failover, an idle
    timeout). The next job on that thread gets a working connection."""
    from django.db import connection

    loop = asyncio.get_running_loop()
    executor = _single_save_thread("test-3212-db")

    def query():
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone()[0]

    def break_it():
        _closable(connection)
        query()
        connection.connection.close()

    try:
        await loop.run_in_executor(executor, break_it)
        results = []
        for _ in range(3):
            try:
                results.append(await loop.run_in_executor(executor, query))
            except Exception as exc:  # noqa: BLE001 - the result is the assertion
                results.append(type(exc).__name__)
    finally:
        executor.shutdown()
    assert results == [1, 1, 1], results


async def test_a_request_scoped_save_runs_on_the_hygienic_pool(monkeypatch):
    """The real spawn path uses the pool, and each job is bracketed."""
    import django.db

    calls = []
    real = django.db.close_old_connections

    def spy():
        calls.append(threading.current_thread().name)
        return real()

    monkeypatch.setattr(django.db, "close_old_connections", spy)
    seen = []
    async with ThreadSensitiveContext():
        await runtime_module._spawn_save(lambda: seen.append(threading.current_thread().name))
    [name] = seen
    assert name.startswith("djust-state-save")
    assert calls == [name, name]


# ---- N3 ------------------------------------------------------------------


async def test_a_reconnect_is_ordered_after_the_old_sessions_running_save(hung_store):
    blocked, release = hung_store
    key = await sync_to_async(_fresh_key)()
    old = await _start(key)
    blocked.add(key)
    assert (await _post(old, key)).status_code == 200  # deferred; its save runs on
    pending = old.runtime._explicit_save_pending
    assert pending is not None and not pending.done()

    blocked.discard(key)  # the reconnect's own mount must not block
    new = await _start(key, sid=old.session_id)

    assert new is not old
    assert new.runtime._explicit_save_pending is pending


async def test_a_navigation_is_ordered_after_the_old_pages_running_save(hung_store):
    blocked, release = hung_store
    key = await sync_to_async(_fresh_key)()
    session = await _start(key)
    blocked.add(key)
    assert (await _post(session, key)).status_code == 200
    old_runtime = session.runtime
    pending = old_runtime._explicit_save_pending
    assert pending is not None and not pending.done()

    blocked.discard(key)
    response = await _post(session, key, {"type": "live_redirect_mount", "url": "/bg/"})
    assert response.status_code == 200
    assert session.runtime is not old_runtime
    assert session.runtime._explicit_save_pending is pending


# ---- #3229 re-review R1 ---------------------------------------------------


class CountPage(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root><span>{{ count }}</span></div>"
    count = state(0, persist="server")

    def get_context_data(self, **kwargs):
        return super().get_context_data(count=self.count, **kwargs)

    @event_handler()
    def increment(self, **kwargs):
        self.count += 1


async def _mount_runtime(view_class):
    from djust.runtime import ViewRuntime
    from djust.tests.test_exposure_runtime import make_request
    from djust.tests.test_runtime_state_save_tt_1894 import MockTransport

    request = await sync_to_async(make_request)()
    transport = MockTransport()
    transport.build_request = lambda: request

    async def fresh_event_request(view):
        return await sync_to_async(make_request)(request.session.session_key)

    transport.explicit_event_request = fresh_event_request
    runtime = ViewRuntime(transport)
    await runtime.dispatch_mount(
        {"type": "mount", "view": __name__ + "." + view_class.__name__, "url": request.path}
    )
    assert not transport.errors, transport.errors
    transport.sent.clear()
    return runtime, transport


INCREMENT = {"type": "event", "event": "increment", "params": {}}


async def test_a_pool_queued_deferral_is_transient_not_terminal(monkeypatch):
    """R1: the save only QUEUED for a pool thread has used no storage time, so
    its deferral is the transient one. Stuck counts from when a save starts
    running; the start bound and the stuck cap are made EQUAL here to show
    they are independent (the review's probe)."""
    one = runtime_module._SaveExecutor(max_workers=1, thread_name_prefix="test-3212-r1")
    monkeypatch.setattr("djust._internal.transport.save_executor._save_executor", one)
    monkeypatch.setattr("djust._internal.transport.save_executor._SAVE_START_TIMEOUT_S", 0.3)
    monkeypatch.setattr(_exposure_sessions, "MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S", 0.3)
    runtime, transport = await _mount_runtime(CountPage)
    gate = threading.Event()
    one.submit(gate.wait, 30)  # every pool thread busy (a hung store elsewhere)
    try:
        async with ThreadSensitiveContext():
            await runtime.dispatch_event(dict(INCREMENT))
        [error] = transport.errors
        assert error["code"] == "state_error"
        assert error.get("transient") is True, error
    finally:
        gate.set()
    one.shutdown()


def test_the_start_bound_is_below_the_stuck_cap():
    assert (
        runtime_module._SAVE_START_TIMEOUT_S < _exposure_sessions.MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S
    )


async def test_a_websocket_save_keeps_its_unbounded_queue_wait(monkeypatch):
    """R1: outside a request's executors (a WebSocket session) there is no
    start bound, as #3206 defined: a save queued behind the session's busy
    sync thread waits, and is acknowledged once it runs."""
    monkeypatch.setattr("djust._internal.transport.save_executor._SAVE_START_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_exposure_sessions, "MAX_EXPLICIT_STATE_SAVE_TIMEOUT_S", 0.05)
    runtime, transport = await _mount_runtime(CountPage)
    gate = threading.Event()
    holding = threading.Event()
    original = runtime_module._spawn_save
    blockers = []

    def hold():
        holding.set()
        gate.wait(30)

    def spawn(run):
        # Occupy the shared sync thread just before the save queues on it.
        blockers.append(asyncio.ensure_future(sync_to_async(hold)()))
        return original(run)

    monkeypatch.setattr("djust._internal.transport.save_executor._spawn_save", spawn)
    dispatch = asyncio.ensure_future(runtime.dispatch_event(dict(INCREMENT)))
    try:
        for _ in range(500):
            if holding.is_set():
                break
            await asyncio.sleep(0.01)
        assert holding.is_set()
        # Well past the (lowered) start bound: still waiting, not deferred.
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert not transport.errors, transport.errors
        assert not dispatch.done()
    finally:
        gate.set()
    await asyncio.wait_for(dispatch, 10)
    await asyncio.gather(*blockers)
    assert not transport.errors, transport.errors
    assert any(legacy_type(f) in {"patch", "html_update"} for f in transport.sent)
