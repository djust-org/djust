"""Server-side bugs from the 2026-12 review: presence, failed events, uploads, tours,
streaming, socket teardown, live queries and database notifications."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.test import override_settings
from django.urls import path

from djust import LiveView, state
from djust.backends.memory import InMemoryPresenceBackend
from djust.backends.registry import reset_presence_backend, set_presence_backend
from djust.decorators import event_handler
from djust.mixins.notifications import NotificationMixin
from djust.presence import PresenceManager, PresenceMixin
from djust.streaming import StreamingMixin
from djust.testing import open_live_page
from djust.tests._frames import effects_of
from djust.tutorials import TutorialMixin, TutorialStep

# --- a handler that raises ---------------------------------------------------

RAN: list[str] = []


class FailingView(LiveView):
    template = "<div dj-root><p>{{ n }}</p></div>"
    n = state(0)

    @event_handler
    def bad(self):
        self.push_event("boom", {})
        self.live_redirect("/elsewhere/")
        self.start_async(self._work)
        raise ValueError("no")

    def _work(self):
        RAN.append("work")

    @event_handler
    def good(self):
        self.n += 1


# --- tours -------------------------------------------------------------------


class TourView(TutorialMixin, LiveView):
    template = "<div dj-root><b id='a'>{{ starts }}</b></div>"
    starts = state(0)
    tutorial_steps = [TutorialStep(target="#a", message="hi", wait_for="never", timeout=30)]

    async def _run_step(self, step):
        self.starts += 1
        RAN.append("step")
        await super()._run_step(step)


class ClosingView(LiveView):
    template = "<div dj-root>x</div>"

    def disconnected(self):
        RAN.append("disconnected")


urlpatterns = [
    path("failing/", FailingView.as_view()),
    path("tour/", TourView.as_view()),
    path("closing/", ClosingView.as_view()),
]


@pytest.fixture
def live(settings, transactional_db):
    RAN.clear()
    with override_settings(ROOT_URLCONF=__name__, ALLOWED_HOSTS=["testserver"]):
        yield


@pytest.mark.asyncio
async def test_a_failed_events_effects_do_not_reach_the_next_event(live):
    page = await sync_to_async(open_live_page)("/failing/")
    async with await page.connect() as socket:
        assert (await socket.send_event("bad", {}))["type"] == "error"
        answer = await socket.send_event("good", {})
        assert effects_of(answer) == []
        assert not answer.get("async_pending")
        await asyncio.sleep(0.1)
    assert RAN == []


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_restart_tutorial_starts_the_tour_again(live, running):
    page = await sync_to_async(open_live_page)("/tour/")

    async def steps(count):
        for _ in range(300):
            if RAN.count("step") >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(RAN)

    async with await page.connect() as socket:
        if running:
            await socket.send_event("start_tutorial", {})
            await steps(1)
        assert (await socket.send_event("restart_tutorial", {}))["type"] != "error"
        await steps(2 if running else 1)


@pytest.mark.asyncio
async def test_channel_layer_error_does_not_stop_the_teardown(live):
    from channels.layers import InMemoryChannelLayer

    page = await sync_to_async(open_live_page)("/closing/")
    socket = await page.connect()
    with patch.object(InMemoryChannelLayer, "group_discard", side_effect=ConnectionError("down")):
        await socket.disconnect()
    assert RAN == ["disconnected"]


# --- presence ----------------------------------------------------------------


class Room(PresenceMixin):
    presence_key = "room:{room}"

    def __init__(self, user, room="a"):
        super().__init__()
        self.user, self.room = user, room
        self.log: list[str] = []
        self._websocket_session_id = user

    def get_presence_user_id(self):
        return self.user

    def _broadcast_presence_change(self):
        self.log.append("broadcast")

    def handle_presence_join(self, presence):
        self.log.append("join")

    def handle_presence_leave(self, presence):
        self.log.append("leave")


@pytest.fixture(params=["memory", "redis"])
def clock(request):
    now = [1_000_000.0]
    if request.param == "memory":
        backend = InMemoryPresenceBackend(timeout=60)
    else:
        fakeredis = pytest.importorskip("fakeredis")
        from djust.backends.redis import RedisPresenceBackend

        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        with patch("redis.from_url", return_value=client):
            backend = RedisPresenceBackend(redis_url="redis://fake:6379/0", timeout=60)
    set_presence_backend(backend)
    with (
        patch("time.time", side_effect=lambda: now[0]),
        patch("djust.presence.time.monotonic", side_effect=lambda: now[0]),
    ):
        yield now
    reset_presence_backend()


def _ids(key):
    return [p["id"] for p in PresenceManager.list_presences(key)]


def test_a_connection_that_expired_joins_again(clock):
    view = Room("ann")
    view.track_presence(meta={"name": "Ann"})
    clock[0] += 61
    assert _ids("room:a") == []
    view.log.clear()
    view.update_presence_heartbeat()
    assert PresenceManager.list_presences("room:a")[0]["meta"] == {"name": "Ann"}
    assert view.log == ["join", "broadcast"]
    # An ordinary heartbeat announces nothing.
    clock[0] += 30
    view.update_presence_heartbeat()
    assert view.log == ["join", "broadcast"]


def test_a_removed_user_stays_removed(clock):
    view = Room("ann")
    view.track_presence()
    PresenceManager.leave_presence("room:a", "ann")
    for _ in range(4):
        clock[0] += 30
        view.update_presence_heartbeat()
    assert _ids("room:a") == []


def test_untrack_leaves_the_room_that_was_joined(clock):
    view = Room("ann")
    view.track_presence()
    view.room = "b"
    clock[0] += 30
    view.update_presence_heartbeat()
    clock[0] += 40
    assert _ids("room:a") == ["ann"]  # the heartbeat reached the room it is in
    view.untrack_presence()
    view.track_presence()
    assert (_ids("room:a"), _ids("room:b")) == ([], ["ann"])
    assert "leave" in view.log


# --- uploads -----------------------------------------------------------------


@pytest.fixture
def uploads():
    from djust.uploads import UploadManager

    manager = UploadManager()
    manager.configure("photos", max_entries=3)
    for ref in ("r1", "r2", "r3"):
        entry = manager.register_entry("photos", ref, f"{ref}.txt", "text/plain", 3)
        assert entry is not None
        manager.add_chunk(ref, 0, ref.encode() + b"!")
        assert manager.complete_upload(ref)
    yield manager
    manager.cleanup()


def _left(manager):
    return [e.ref for e in manager.get_entries("photos")]


def test_an_entry_taken_with_next_is_consumed_and_still_readable(uploads):
    entry = next(uploads.consume_entries("photos"))
    assert _left(uploads) == ["r2", "r3"]
    assert entry.data == b"r1!"
    assert [e.ref for e in uploads.consume_entries("photos")] == ["r2", "r3"]
    assert _left(uploads) == []
    assert entry.data == b""  # its temp file is gone by now


def test_the_entry_a_handler_raised_on_stays(uploads):
    from djust.runtime import _abandon_failed_turn

    view = SimpleNamespace(_upload_manager=uploads)

    next(uploads.consume_entries("photos"))  # an earlier handler, which succeeded
    started = time.perf_counter()

    def handler():
        for entry in uploads.consume_entries("photos"):
            if entry.ref == "r2":
                raise ValueError("storage is down")

    try:
        handler()
    except ValueError:
        _abandon_failed_turn(view, started)
    assert _left(uploads) == ["r2", "r3"]
    assert [e.data for e in uploads.consume_entries("photos")][0] == b"r2!"


def test_a_later_failure_does_not_bring_a_consumed_entry_back(uploads):
    from djust.runtime import _abandon_failed_turn

    next(uploads.consume_entries("photos"))
    _abandon_failed_turn(SimpleNamespace(_upload_manager=uploads), time.perf_counter())
    assert _left(uploads) == ["r2", "r3"]


# --- streaming ---------------------------------------------------------------


@pytest.mark.parametrize(
    "html, selector, expected",
    [
        (
            '<div id="m"><div>a</div><div>b</div></div><div>c</div>',
            "#m",
            "<div>a</div><div>b</div>",
        ),
        ('<li data-id="x">no</li>\n<ul id="x">\n<li>é</li>\n</ul>', "#x", "\n<li>é</li>\n"),
        (
            '<div id="m"><!-- </div> --><script>"</div>"</script>z</div>',
            "#m",
            '<!-- </div> --><script>"</div>"</script>z',
        ),
        ("<p dj-stream='log'>a &amp; b</p>", "[dj-stream='log']", "a &amp; b"),
        ('<div id="m">never closed', "#m", "never closed"),
        ("<p>a</p>", "#missing", "<p>a</p>"),
        ("<p>a</p>", ".cls", "<p>a</p>"),
    ],
)
def test_extract_element_html(html, selector, expected):
    assert StreamingMixin._extract_element_html(html, selector) == expected


# --- live queries ------------------------------------------------------------


def test_recovery_refreshes_a_page_that_names_its_tables(monkeypatch):
    from djust._internal.state import live_queries as _live_queries
    from djust._internal.state.live_queries import Change, _matches

    monkeypatch.setattr(_live_queries, "live_tables", lambda view: (True, frozenset({"b", "a"})))
    view = object()
    assert _matches(view, Change(frozenset(), unknown=True, missed=True)) == (["a", "b"],)
    assert _matches(view, Change(frozenset(), unknown=True)) is None
    assert _matches(view, Change(frozenset({"a"}))) == (["a"],)


# --- database notifications --------------------------------------------------


def test_dsn_values_are_quoted(settings, monkeypatch):
    from djust.db.notifications import _build_dsn, _dsn_from_url

    monkeypatch.delenv("DJUST_NOTIFY_DATABASE_URL", raising=False)
    database = {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "h",
        "PORT": 5432,
        "NAME": "app",
        "USER": "u",
        "PASSWORD": "p w'x\\",
    }
    with patch.object(settings, "DATABASES", {"default": database}):
        assert _build_dsn() == "host=h port=5432 dbname=app user=u password='p w\\'x\\\\'"
    assert _dsn_from_url("postgres://u:p%20w@h/app") == "host=h dbname=app user=u password='p w'"


class Listening(NotificationMixin):
    pass


@pytest.mark.asyncio
async def test_listen_from_an_async_handler_starts_the_listener():
    from djust.db.notifications import PostgresNotifyListener

    calls, down = [], [True]

    class Listener:
        async def ensure_listening(self, channel):
            calls.append(channel)
            if down[0]:
                raise ConnectionError("down")

    view = Listening()
    with patch.object(PostgresNotifyListener, "instance", return_value=Listener()):
        view.listen("orders")
        await asyncio.sleep(0.01)
        assert calls == ["orders"]
        down[0] = False
        view.listen("orders")  # the first start failed: try again
        await asyncio.sleep(0.01)
        view.listen("orders")  # and now it is running
        await asyncio.sleep(0.01)
    assert calls == ["orders", "orders"]
