"""Live queries: a page refreshes when a table it reads is written, by any code.

Each page test runs over a real WebSocket and a real SSE stream. The write is
always plain ORM code that knows nothing of djust, as a task or an admin save is.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import authenticate, login
from django.contrib.auth.models import Group, User
from django.db import connection, transaction
from django.test import RequestFactory
from django.urls import include, path

from djust import LiveView, event_handler, sse, state
from djust._internal.state import live_queries as _live_queries
from djust.sse import sse_urlpatterns
from djust.testing import open_live_page, with_live_session

pytestmark = [pytest.mark.django_db(transaction=True)]

RENDERS: list = []
CHANGES: list = []
ALLOW = {"value": True}

ROWS = "<div dj-root><ul>{% for g in groups %}<li>{{ g.name }}</li>{% endfor %}</ul><b>{{ n }}</b></div>"


class _Page(LiveView):
    template = ROWS
    n = state(0)
    live_queries_interval = 0.0

    def check_permissions(self, request):
        return ALLOW["value"]

    def get_context_data(self, **kwargs):
        RENDERS.append(type(self).__name__)
        return {**super().get_context_data(**kwargs), "groups": Group.objects.order_by("id")}


class Live(_Page):
    live_queries = True

    @event_handler()
    def add(self, **kwargs):
        Group.objects.create(name="own")


class NotLive(_Page):
    pass


class Held(_Page):
    """Keeps the QuerySet it evaluated in ``mount()``."""

    live_queries = True

    def mount(self, request, **kwargs):
        self._groups = Group.objects.order_by("id")
        len(self._groups)

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "groups": self._groups}


class Copied(LiveView):
    """Copies the rows in ``mount()`` and loads them again in the hook."""

    template = ROWS
    live_queries = True
    groups = state(default_factory=list)
    n = state(0)

    def mount(self, request, **kwargs):
        self._load()

    def _load(self):
        self.groups = list(Group.objects.order_by("id").values("id", "name"))

    def handle_live_change(self, tables):
        CHANGES.append(tables)
        self._load()


class Named(_Page):
    """Reads groups, but asks to be refreshed for users only."""

    live_queries = [User]


class Slow(_Page):
    live_queries = True
    live_queries_interval = 0.4


class LivePanel(LiveView):
    """Embedded, live, and copies its rows."""

    live_queries = True
    template = "<div><i>{{ names }}</i></div>"
    names = state("")

    def mount(self, request, **kwargs):
        self._load()

    def _load(self):
        self.names = ",".join(Group.objects.values_list("name", flat=True))

    def handle_live_change(self, tables):
        CHANGES.append(tables)
        self._load()


class Host(LiveView):
    """Not live itself: the view it embeds is."""

    template = (
        "{% load live_tags %}<div dj-root><p>host</p>"
        "{% live_render 'djust.tests.test_live_queries.LivePanel' %}</div>"
    )


urlpatterns = [
    path("host/", Host.as_view()),
    path("live/", Live.as_view()),
    path("notlive/", NotLive.as_view()),
    path("held/", Held.as_view()),
    path("copied/", Copied.as_view()),
    path("named/", Named.as_view()),
    path("slow/", Slow.as_view()),
    path("djust/", include(sse_urlpatterns)),
]


@pytest.fixture(autouse=True)
def _setup(settings, monkeypatch):
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["*"]
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": True}
    monkeypatch.setattr(sse, "_SESSION_LINGER_S", 0)
    monkeypatch.setattr("djust._internal.exposure.auth.session_recheck_interval", lambda: 0.0)
    ALLOW["value"] = True
    RENDERS.clear()
    CHANGES.clear()
    _live_queries._recent.clear()
    yield
    _live_queries._dispatcher.flush()
    _live_queries._registered.clear()


@pytest.fixture
def delivered(monkeypatch):
    """Every batch the dispatcher hands on, without a page."""
    batches: list = []
    monkeypatch.setattr(_live_queries, "deliver", batches.append)

    def tables():
        assert _live_queries._dispatcher.flush()
        return set().union(*(b.tables for b in batches)) if batches else set()

    tables.batches = batches
    return tables


async def _open(url, transport):
    page = await sync_to_async(open_live_page)(url)
    live = await (page.connect(timeout=10) if transport == "ws" else page.connect_sse(timeout=10))
    return live


both = pytest.mark.parametrize("transport", ["ws", "sse"])
add_group = sync_to_async(lambda name: Group.objects.create(name=name))


@both
@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/live/", "/held/", "/copied/"])
async def test_a_write_elsewhere_reaches_the_page(transport, url):
    live = await _open(url, transport)
    await add_group("from-a-task")
    frame = await live.receive(("render",), timeout=5)
    assert "from-a-task" in json.dumps(frame)
    if url == "/copied/":
        assert CHANGES == [["auth_group"]]
    await live.close()


@both
@pytest.mark.asyncio
async def test_an_embedded_view_can_be_the_live_one(transport):
    live = await _open("/host/", transport)
    await add_group("in-the-panel")
    while "in-the-panel" not in json.dumps(list(live.frames)):
        await live.receive(timeout=5)
    assert CHANGES == [["auth_group"]]
    await live.close()


@both
@pytest.mark.asyncio
async def test_other_tables_and_other_views_stay_quiet(transport):
    live, plain = await _open("/live/", transport), await _open("/notlive/", transport)
    RENDERS.clear()
    await sync_to_async(User.objects.create)(username="someone")
    await add_group("seen-by-live-only")
    assert "seen-by-live-only" in json.dumps(await live.receive(("render",), timeout=5))
    await plain.receive_nothing(within=0.2)
    assert RENDERS == ["Live"]  # once: not for the user row
    await live.close()
    await plain.close()


@pytest.mark.asyncio
async def test_a_view_that_names_its_tables_wakes_for_those_only():
    live = await _open("/named/", "ws")
    RENDERS.clear()
    await add_group("not-named")
    await live.receive_nothing(within=0.2)
    assert RENDERS == []
    await sync_to_async(User.objects.create)(username="someone")
    assert "not-named" in json.dumps(await live.receive(("render",), timeout=5))
    await live.close()


@both
@pytest.mark.asyncio
async def test_the_writer_renders_once_and_its_peer_is_refreshed(transport):
    writer, peer = await _open("/live/", transport), await _open("/live/", transport)
    RENDERS.clear()
    await writer.send_event("add")
    assert "own" in json.dumps(await peer.receive(("render",), timeout=5))
    await asyncio.sleep(0.2)
    assert RENDERS == ["Live", "Live"]  # the event's own render, and the peer's
    await writer.close()
    await peer.close()


@both
@pytest.mark.asyncio
async def test_a_refresh_is_authorized_afresh(transport):
    live = await _open("/live/", transport)
    ALLOW["value"] = False
    await add_group("secret")
    await asyncio.sleep(0.4)
    assert "secret" not in json.dumps(list(live.frames))


@pytest.mark.asyncio
async def test_the_interval_bounds_a_busy_table():
    live = await _open("/slow/", "ws")
    RENDERS.clear()
    started = time.monotonic()
    for i in range(12):
        await add_group(f"busy{i}")
        await asyncio.sleep(0.03)
    while "busy11" not in json.dumps(list(live.frames)):
        await live.receive(("render",), timeout=5)
    elapsed = time.monotonic() - started
    assert len(RENDERS) <= 2 + elapsed / 0.4
    await live.close()


@pytest.mark.asyncio
async def test_a_write_between_the_read_and_the_registration_is_not_lost(monkeypatch):
    real = _live_queries.sync
    held: list = []
    monkeypatch.setattr(_live_queries, "sync", lambda target, view: held.append((target, view)))
    live = await _open("/live/", "ws")
    await add_group("in-the-gap")
    await sync_to_async(_live_queries._dispatcher.flush)()
    await live.receive_nothing(within=0.1)
    real(*held[-1])
    assert "in-the-gap" in json.dumps(await live.receive(("render",), timeout=5))
    await live.close()


@both
@pytest.mark.asyncio
async def test_a_closed_page_is_forgotten(transport):
    live = await _open("/live/", transport)
    assert len(_live_queries._registered) == 1
    await live.close()
    for _ in range(50):
        if not _live_queries._registered:
            break
        await asyncio.sleep(0.02)
    assert not _live_queries._registered


@pytest.mark.asyncio
async def test_off_by_default(settings):
    settings.DJUST_CONFIG = {k: v for k, v in settings.DJUST_CONFIG.items() if k != "live_queries"}
    live = await _open("/live/", "ws")
    await add_group("unseen")
    await live.receive_nothing(within=0.2)
    assert not _live_queries._registered
    await live.close()


# -- what counts as a write -----------------------------------------------------------------


def test_a_rollback_reports_nothing(delivered):
    with pytest.raises(RuntimeError), transaction.atomic():
        Group.objects.create(name="a")
        raise RuntimeError
    assert delivered() == set()


def test_a_write_is_reported_only_after_its_commit(delivered):
    with transaction.atomic():
        Group.objects.create(name="a")
        time.sleep(_live_queries._BATCH_S * 3)
        assert delivered.batches == []
    assert delivered() == {"auth_group"}


def test_a_table_written_again_after_a_savepoint_rollback_is_reported(delivered):
    with transaction.atomic():
        with pytest.raises(RuntimeError), transaction.atomic():
            Group.objects.create(name="a")
            raise RuntimeError
        Group.objects.create(name="b")
    assert delivered() == {"auth_group"}


def test_a_table_written_again_after_a_full_rollback_is_reported(delivered):
    for fail in (True, False):
        try:
            with transaction.atomic():
                Group.objects.create(name="a")
                if fail:
                    raise RuntimeError
        except RuntimeError:
            pass
    assert delivered() == {"auth_group"}


def test_many_saves_are_few_batches_and_one_commit_hook(delivered):
    with transaction.atomic():
        for i in range(50):
            Group.objects.create(name=str(i))
        assert len(connection.run_on_commit) == 1
    assert delivered() == {"auth_group"}
    assert len(delivered.batches) == 1


def test_a_login_wakes_nobody(delivered, settings):
    User.objects.create_user("jo", password="pw-for-a-test")  # noqa: S106
    delivered()
    delivered.batches.clear()
    request = with_live_session(RequestFactory().get("/"))
    login(request, authenticate(request, username="jo", password="pw-for-a-test"))  # noqa: S106
    assert delivered() == set()
    User.objects.filter(username="jo").update(last_login=None, first_name="Jo")
    assert delivered() == {"auth_user"}


def test_a_statement_it_cannot_read_is_reported_as_unknown(delivered):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE auth_group SET name = name")  # a bare name: not trusted
    delivered()
    assert [b.unknown for b in delivered.batches] == [True]


def test_reporting_never_breaks_the_write(monkeypatch):
    def broken(*args):
        raise ValueError("no")

    monkeypatch.setattr(_live_queries._dispatcher, "add", broken)
    Group.objects.create(name="kept")
    assert Group.objects.filter(name="kept").exists()


# -- other processes ------------------------------------------------------------------------


class _FakeSharedLayer:
    """A layer other processes read: what was sent, and a queue to receive from."""

    def __init__(self):
        self.sent, self.groups, self.queue = [], [], asyncio.Queue()

    async def group_send(self, group, message):
        self.sent.append((group, message))

    async def new_channel(self, prefix="x"):
        return prefix + ".1!a"

    async def group_add(self, group, channel):
        self.groups.append((group, channel))

    async def receive(self, channel):
        return await self.queue.get()


def test_a_batch_goes_to_the_other_processes(monkeypatch):
    layer = _FakeSharedLayer()
    monkeypatch.setattr(_live_queries, "_shared_layer", lambda: layer)
    Group.objects.create(name="a")
    assert _live_queries._dispatcher.flush()
    ((group, message),) = layer.sent
    assert group == _live_queries.GROUP
    assert message["tables"] == ["auth_group"] and message["unknown"] is False
    # Its own message comes back to it through the group, and is not a second change.
    seen: list = []
    monkeypatch.setattr(_live_queries, "deliver", seen.append)
    _live_queries.receive_message(message)
    assert seen == []
    _live_queries.receive_message({**message, "process": "another"})
    assert seen == [_live_queries.Change(frozenset({"auth_group"}))]


@pytest.mark.parametrize("message", [None, {}, {"tables": 5}, {"tables": [1, {"a": 2}]}])
def test_a_malformed_message_names_no_table(monkeypatch, message):
    seen: list = []
    monkeypatch.setattr(_live_queries, "deliver", seen.append)
    _live_queries.receive_message(message)
    assert all(change == _live_queries.Change(frozenset()) for change in seen)


@pytest.mark.asyncio
async def test_a_page_refreshes_for_a_write_in_another_process(monkeypatch):
    layer = _FakeSharedLayer()
    monkeypatch.setattr(_live_queries, "_shared_layer", lambda: layer)
    monkeypatch.setattr(_live_queries, "_listener", None)
    live = await _open("/live/", "ws")
    await asyncio.sleep(0.1)
    assert [group for group, _ in layer.groups] == [_live_queries.GROUP]
    monkeypatch.setattr(_live_queries, "enabled", lambda: False)  # this process stays silent
    await add_group("over-the-layer")
    await layer.queue.put({"type": "djust.live", "process": "other", "tables": ["auth_group"]})
    # Joining the group wakes the page once, for what was written before it had joined.
    while "over-the-layer" not in json.dumps(list(live.frames)):
        await live.receive(("render",), timeout=5)
    _live_queries._listener._task.cancel()
    await live.close()


def test_a_forked_worker_starts_its_own_thread(monkeypatch):
    dispatcher = _live_queries._Dispatcher()
    seen: list = []
    monkeypatch.setattr(_live_queries, "deliver", seen.append)
    dispatcher.add(frozenset({"a"}))
    assert dispatcher.flush()
    first = dispatcher._thread
    dispatcher._pid -= 1  # as a fork leaves it
    monkeypatch.setattr(_live_queries, "_process_token", _live_queries._process_token)
    dispatcher.add(frozenset({"b"}))
    assert dispatcher.flush()
    assert dispatcher._thread is not first and isinstance(dispatcher._thread, threading.Thread)
    assert [set(change.tables) for change in seen] == [{"a"}, {"b"}]


# -- the check ------------------------------------------------------------------------------


def _v039():
    from djust.checks.components import check_live_queries_setting

    return check_live_queries_setting(None)


def test_the_check_names_the_views_that_ask_while_the_setting_is_off(settings):
    assert _v039() == []
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": False}
    (message,) = _v039()
    assert message.id == "djust.V039"
    assert "test_live_queries.Live," in message.msg and "NotLive" not in message.msg
    settings.SILENCED_SYSTEM_CHECKS = ["djust.V039"]
    settings.DJUST_CONFIG = {"suppress_checks": ["V039"]}
    assert _v039() == []
