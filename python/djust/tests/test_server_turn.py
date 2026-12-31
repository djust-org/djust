"""One body for every turn the server starts (``djust._internal.transport.server_turn``).

A push, a NOTIFY and a tick do the same thing over the WebSocket, over the
WebSocket with the worker pool, and over SSE. Each case here runs on all three.
"""

import asyncio

import pytest

from djust import LiveView, event_handler, state
from djust._internal.transport.server_turn import HookCall, PushWork, ServerWork, UploadWork
from djust.tests._frames import effects_of, legacy_type
from djust.tests.test_skip_render_force_parity_2834 import _mounted_consumer
from djust.tests.test_stream_only_parity_3639 import _sse_runtime

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]

LOG = []


class Board(LiveView):
    exposure_policy = "explicit"
    template = '<div dj-root dj-id="0">n={{ n }}</div>'
    n = state(0)
    tick = ""

    def mount(self, request, **kwargs):
        self.set_activity_visible("panel", False)

    @event_handler()
    def release(self, **kwargs):
        LOG.append("released")

    def _do(self, what):
        LOG.append(what)
        if what == "add":
            self.n += 1
        elif what == "quiet":
            self._skip_render = True
            self.push_event("quiet", {})
        elif what == "raise":
            self.n += 1
            raise ValueError("hook failed")
        elif what == "show":
            self.n += 1
            self.set_activity_visible("panel", True)

    def handle_push(self, what, **kwargs):
        self._do(what)

    def handle_info(self, message):
        self._do(message["payload"])

    def handle_tick(self):
        self._do(self.tick)


class Socket:
    def __init__(self, consumer):
        self.port, self.view = consumer, consumer.view_instance
        self.frames = consumer.sent

    async def push(self, what):
        await self.port.server_push({"handler": "handle_push", "payload": {"what": what}})

    async def notify(self, what):
        await self.port._db_notify_to_view({"channel": "c", "payload": what})

    async def tick(self, what):
        self.view.__dict__["tick"] = what
        return await self.port._tick_once()


class Stream(Socket):
    def __init__(self, runtime, session):
        self.port, self.view, self.frames = runtime, runtime.view_instance, session.frames
        runtime._mount_sent_for = self.view

    async def push(self, what):
        await self.port.server_push(
            self.view, {"handler": "handle_push", "payload": {"what": what}}
        )

    async def notify(self, what):
        await self.port.db_notify(self.view, {"type": "db_notify", "channel": "c", "payload": what})

    async def tick(self, what):
        self.view.__dict__["tick"] = what
        return await self.port._tick_once(self.view)


@pytest.fixture(params=["websocket", "pool", "sse"])
def connect(request, monkeypatch):
    LOG.clear()
    if request.param == "pool":
        from djust import worker_pool

        monkeypatch.setattr(worker_pool, "offload_enabled", lambda: True)

    async def connect():
        if request.param == "sse":
            page = Stream(*await _sse_runtime(Board()))
        else:
            page = Socket(await _mounted_consumer(Board))
        LOG.clear()
        page.frames.clear()
        return page

    return connect


def _renders(page):
    return [f for f in page.frames if legacy_type(f) in ("patch", "html_update")]


@pytest.mark.parametrize("kind", ["push", "notify", "tick"])
async def test_a_hook_that_changes_state_sends_one_tagged_frame(connect, kind):
    page = await connect()

    await getattr(page, kind)("add")

    (frame,) = _renders(page)
    assert "n=1" in str(frame.get("patches") or frame.get("html")), frame
    assert frame["source"] == ("tick" if kind == "tick" else "broadcast")
    assert bool(frame.get("broadcast")) is (kind != "tick")


@pytest.mark.parametrize("kind", ["push", "notify", "tick"])
async def test_a_hook_that_skips_sends_its_effects_and_no_render(connect, kind):
    page = await connect()

    await getattr(page, kind)("quiet")

    assert not _renders(page), page.frames
    assert [e["event"] for e in effects_of(page.frames, "push_event")] == ["quiet"]


@pytest.mark.parametrize("kind", ["push", "notify"])
async def test_a_hook_that_raises_sends_nothing_and_the_next_turn_works(connect, kind):
    page = await connect()

    await getattr(page, kind)("raise")
    assert not page.frames, page.frames

    await getattr(page, kind)("add")
    assert len(_renders(page)) == 1, page.frames


async def test_a_tick_that_raises_leaves_the_lock_free(connect):
    page = await connect()

    with pytest.raises(ValueError, match="hook failed"):
        await page.tick("raise")

    await page.push("add")
    assert len(_renders(page)) == 1, page.frames


@pytest.mark.parametrize("kind", ["push", "notify", "tick"])
async def test_events_waiting_for_an_activity_run_when_the_turn_shows_it(connect, kind):
    """Before, only a NOTIFY over the WebSocket released them; after any other
    server turn they waited for the user's next event."""
    page = await connect()
    page.view._queue_deferred_activity_event("panel", "release", {})

    await getattr(page, kind)("add")
    assert "released" not in LOG, LOG

    await getattr(page, kind)("show")
    assert LOG[-2:] == ["show", "released"], LOG


async def test_work_started_by_a_hook_runs_after_the_lock_is_free(connect):
    page = await connect()
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    page.view.handle_work = lambda: page.view.start_async(
        lambda: loop.call_soon_threadsafe(done.set)
    )

    event = {"handler": "handle_work", "payload": {}}
    if isinstance(page, Stream):
        await page.port.server_push(page.view, event)
    else:
        await page.port.server_push(event)

    await asyncio.wait_for(done.wait(), 30)


async def test_a_push_for_another_tenant_is_dropped_inside_the_turn(connect, monkeypatch):
    """It is checked on arrival too, but the turn that held the lock meanwhile
    may have moved the view to another tenant."""
    page = await connect()
    monkeypatch.setattr("djust.push.view_tenant_scope", lambda view: "acme")
    work = PushWork(
        [
            {"handler": "handle_push", "payload": {"what": "add"}, "tenant_scope": "globex"},
            {"handler": "handle_push", "payload": {"what": "quiet"}, "tenant_scope": "acme"},
        ]
    )

    await work.run(page.port, page.view)

    assert LOG == ["quiet"]
    assert work.ran and not work.render


class _Steps(ServerWork):
    """Two calls; the first one's failure is caught, the second's is not."""

    def calls(self, port, view):
        try:
            yield HookCall(view, ("first",))
        except ValueError as exc:
            self.failures.append(exc)
        self.ran = True
        yield HookCall(view, ("second",))


@pytest.mark.parametrize("sync", [False, True])
async def test_a_failure_is_raised_where_the_work_asked_for_the_call(sync):
    seen = []

    def hook(name):
        seen.append(name)
        raise ValueError(name)

    work = _Steps()
    with pytest.raises(ValueError, match="second"):
        if sync:
            work.run_sync(None, hook)
        else:
            await work.run(None, hook)

    assert seen == ["first", "second"]
    assert [str(exc) for exc in work.failures] == ["first"]
    assert work.ran


async def test_an_upload_hook_does_not_run_for_an_upload_the_view_dropped():
    class View:
        def handle_upload_complete(self, name):
            raise AssertionError("called")

    work = UploadWork("handle_upload_complete", ("file",), live=lambda view: False)
    await work.run(None, View())
    assert not work.ran and not work.render
