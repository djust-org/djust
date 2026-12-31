"""Islands: a region of the page loads its own data and is updated without the page.

The page tests run over a real WebSocket, a real SSE stream and the HTTP
fallback. ``PAGE`` counts how often the page's own context was built and
``LOADS`` names each island load, so "alone" is asserted, not assumed.
"""

from __future__ import annotations

import json
import threading
import time

import django
import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Group, User
from django.template import engines
from django.test import RequestFactory
from django.urls import include, path

from djust import LiveView, event_handler, sse, state
from djust._internal.state import live_queries as _live_queries
from djust.islands import BoundIsland, Island, declared, island
from djust.sse import sse_urlpatterns
from djust.testing import open_live_page

pytestmark = [pytest.mark.django_db(transaction=True)]

PAGE: list = []
LOADS: list = []
FAIL = {"value": False}
GATE = threading.Event()

TEMPLATES = {
    "groups.html": "<ul>{% for g in groups %}<li>{{ g.name }}</li>{% endfor %}</ul>"
    '<button dj-click="add">Add</button>',
    "users.html": "<b>{{ period }}:{{ users }}</b>",
    "slow.html": "<i>slow {{ n }}</i>",
    "person.html": "[{{ person.username }}|{{ person.password }}|{{ title }}|{{ request.path }}]"
    '<input dj-model="secret">',
    "part.html": "<div dj-root>{% partialdef box %}<b>{{ n }}</b>{% endpartialdef %}{{ box }}</div>",
    "wait.html": "<p>{% if failed %}failed{% else %}waiting{% endif %}</p>",
}


class _Counted(LiveView):
    def get_context_data(self, **kwargs):
        PAGE.append(type(self).__name__)
        return super().get_context_data(**kwargs)


class Board(_Counted):
    template = "<div dj-root><h1>{{ title }}</h1>{{ groups }}<hr>{{ users }}</div>"
    title = state("one")
    period = state("week")

    @island("groups.html")
    def groups(self):
        LOADS.append("groups")
        return {"groups": Group.objects.order_by("id")}

    @island("users.html")
    def users(self):
        LOADS.append("users")
        return {"period": self._label(), "users": User.objects.count()}

    def _label(self):
        return self.period

    @event_handler()
    def add(self, **kwargs):
        Group.objects.create(name="added%d" % Group.objects.count())

    @event_handler()
    def add_both(self, **kwargs):
        Group.objects.create(name="both")
        User.objects.create(username="both")

    @event_handler()
    def rename(self, **kwargs):
        self.title = "two"

    @event_handler()
    def month(self, **kwargs):
        self.period = "month"

    @event_handler()
    def again(self, **kwargs):
        self.users.refresh()

    @event_handler()
    def nothing(self, **kwargs):
        pass


class Holds(Board):
    """The view keeps rows on itself, so a write to their table renders the page."""

    template = "<div dj-root><em>{{ held|length }}</em>{{ groups }}{{ users }}</div>"

    def mount(self, request, **kwargs):
        self._rows = Group.objects.all()

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "held": list(self._rows)}


class PageReads(Board):
    """The page itself reads groups too."""

    template = "<div dj-root><em>{{ count }}</em>{{ groups }}{{ users }}</div>"

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "count": Group.objects.count()}


class Lazy(_Counted):
    template = "<div dj-root><h1>{{ title }}</h1>{{ slow }}</div>"
    title = state("one")

    @island("slow.html", lazy=True, placeholder="wait.html", poll=30)
    def slow(self):
        LOADS.append("slow")
        if FAIL["value"]:
            raise RuntimeError("no database")
        count = Group.objects.count()
        GATE.wait(5)
        return {"n": count}

    @event_handler()
    def add(self, **kwargs):
        Group.objects.create(name="added%d" % len(LOADS) + str(time.monotonic()))

    @event_handler()
    def rename(self, **kwargs):
        self.title = "two"

    @event_handler()
    def now(self, **kwargs):
        self.slow.refresh()


class Hooked(Lazy):
    """``handle_async_result`` may change the page, so the page renders with the island."""

    def handle_async_result(self, name, result=None, error=None):
        self.title = name


class Twice(_Counted):
    """An island placed twice has no single node to patch."""

    template = "<div dj-root>{{ groups }}{{ groups }}</div>"
    groups = Board.__dict__["groups"]

    @event_handler()
    def add(self, **kwargs):
        Group.objects.create(name="added")


class Live(Board):
    live_queries = True


class Guarded(LiveView):
    template = "<div dj-root>{{ title }}{{ person }}</div>"
    title = state("page-only")
    secret = state("kept")

    @island("person.html")
    def person(self):
        return {"person": User.objects.first()}

    @event_handler()
    def show(self, **kwargs):
        self.title = self.secret


urlpatterns = [
    path("live/", Live.as_view()),
    path("guarded/", Guarded.as_view()),
    path("board/", Board.as_view()),
    path("reads/", PageReads.as_view()),
    path("holds/", Holds.as_view()),
    path("lazy/", Lazy.as_view()),
    path("hooked/", Hooked.as_view()),
    path("twice/", Twice.as_view()),
    path("djust/", include(sse_urlpatterns)),
]


@pytest.fixture(autouse=True)
def _setup(settings, monkeypatch, tmp_path):
    for name, source in TEMPLATES.items():
        (tmp_path / name).write_text(source)
    settings.TEMPLATES = [
        {**entry, "DIRS": [str(tmp_path), *entry.get("DIRS", [])]} for entry in settings.TEMPLATES
    ]
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["*"]
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    monkeypatch.setattr(sse, "_SESSION_LINGER_S", 0)
    FAIL["value"] = False
    GATE.set()
    PAGE.clear()
    LOADS.clear()
    yield
    _live_queries._dispatcher.flush()
    _live_queries._registered.clear()
    engines._engines = {}


async def _open(url, transport):
    page = await sync_to_async(open_live_page)(url)
    live = await (page.connect(timeout=10) if transport == "ws" else page.connect_sse(timeout=10))
    PAGE.clear()
    LOADS.clear()
    return live


async def _event(live, name, **params):
    """The frame that answers the event, as text."""
    return json.dumps(await live.send_event(name, params, timeout=5))


async def _until(live, text):
    """Read frames until one holds ``text``: a background load answers later."""
    while text not in json.dumps(list(live.frames)):
        await live.receive(timeout=5)
    return json.dumps(list(live.frames))


both = pytest.mark.parametrize("transport", ["ws", "sse"])


@both
@pytest.mark.asyncio
async def test_a_write_updates_the_island_that_read_the_table_and_nothing_else(transport):
    live = await _open("/board/", transport)
    frame = await _event(live, "add")
    assert "added" in frame and '"patches"' in frame
    assert (PAGE, LOADS) == ([], ["groups"])
    # The tree and the version it left are what the next page render starts from.
    frame = await _event(live, "rename")
    assert "two" in frame and "added" not in frame
    assert (PAGE, LOADS) == (["Board"], ["groups"])
    assert "added1" in await _event(live, "add")
    await live.close()


@both
@pytest.mark.asyncio
async def test_two_islands_share_one_frame(transport):
    live = await _open("/board/", transport)
    frame = await _event(live, "add_both")
    assert "both" in frame and "week:1" in frame
    assert (PAGE, sorted(LOADS)) == ([], ["groups", "users"])
    assert "two" in await _event(live, "rename")
    await live.receive_nothing(within=0.1)  # the client's version check found no gap
    await live.close()


@both
@pytest.mark.asyncio
async def test_a_value_the_method_reads_reloads_its_island_only(transport):
    live = await _open("/board/", transport)
    assert "month:0" in await _event(live, "month")  # read through self._label()
    assert LOADS == ["users"]
    await live.close()


@both
@pytest.mark.asyncio
async def test_refresh_and_a_refresh_button(transport):
    live = await _open("/board/", transport)
    await sync_to_async(User.objects.create)(username="elsewhere")
    assert "week:1" in await _event(live, "again")
    assert (PAGE, LOADS) == ([], ["users"])
    await sync_to_async(User.objects.create)(username="elsewhere2")
    await live.send_event("refresh_island", {"name": "users"})
    await _until(live, "week:2")
    assert (PAGE, LOADS) == ([], ["users", "users"])
    await live.close()


@pytest.mark.asyncio
async def test_a_turn_that_touches_no_island_loads_none():
    live = await _open("/board/", "ws")
    await live.send_event("nothing")
    await live.send_event("refresh_island", {"name": "title"})
    assert (PAGE, LOADS) == ([], [])
    await live.close()


@pytest.mark.parametrize("url", ["/reads/", "/holds/"])
@pytest.mark.asyncio
async def test_the_page_renders_when_it_shows_the_table_itself(url):
    live = await _open(url, "ws")
    frame = await _event(live, "add")
    assert "added" in frame and '"1"' in frame
    assert (len(PAGE), LOADS) == (1, ["groups"])
    await live.close()


@pytest.mark.asyncio
async def test_an_island_without_one_place_falls_back_to_the_page():
    live = await _open("/twice/", "ws")
    assert (await _event(live, "add")).count("added") == 2
    assert PAGE == ["Twice"]
    await live.close()


@both
@pytest.mark.asyncio
async def test_a_lazy_island_loads_when_seen_and_alone(transport):
    page = await sync_to_async(open_live_page)("/lazy/")
    assert "waiting" in page.html and "dj-viewport-top" in page.html
    assert "dj-poll" not in page.html and LOADS == []
    live = await (page.connect(timeout=10) if transport == "ws" else page.connect_sse(timeout=10))
    PAGE.clear()
    assert "waiting" not in await _event(live, "rename")  # still its placeholder
    assert (PAGE, LOADS) == (["Lazy"], [])
    await live.send_event("refresh_island", {"name": "slow"})
    await _until(live, "slow 0")
    frames = json.dumps(list(live.frames))
    assert "dj-poll-interval" in frames and "30000" in frames
    # The trigger went with the placeholder: a patch never takes a dj-* attribute away.
    assert '"type": "Replace"' in frames
    assert (PAGE, LOADS) == (["Lazy"], ["slow"])
    await sync_to_async(Group.objects.create)(name="x")
    await live.send_event("refresh_island", {"name": "slow"})
    await _until(live, "slow 1")
    assert PAGE == ["Lazy"]
    await live.close()


@both
@pytest.mark.asyncio
async def test_a_failed_lazy_load_is_shown_in_the_island(transport):
    live = await _open("/lazy/", transport)
    FAIL["value"] = True
    await live.send_event("refresh_island", {"name": "slow"})
    await _until(live, "failed")
    assert "no database" not in json.dumps(list(live.frames))
    FAIL["value"] = False
    await live.send_event("now")
    await _until(live, "slow 0")
    assert PAGE == []
    await live.close()


@both
@pytest.mark.asyncio
async def test_the_answer_does_not_wait_for_the_lazy_island_it_makes_stale(transport):
    live = await _open("/lazy/", transport)
    await live.send_event("refresh_island", {"name": "slow"})
    await _until(live, "slow 0")
    GATE.clear()
    assert "slow 1" not in await _event(live, "add")  # answered while the load waits
    GATE.set()
    await _until(live, "slow 1")
    assert "two" in await _event(live, "rename")
    assert PAGE == ["Lazy"]
    await live.close()


@both
@pytest.mark.asyncio
async def test_live_queries_reload_only_the_island_that_read_the_table(transport, settings):
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": True}
    live = await _open("/live/", transport)
    await sync_to_async(Group.objects.create)(name="elsewhere")
    await _until(live, "elsewhere")
    assert LOADS == ["groups"]
    await live.close()


@pytest.mark.asyncio
async def test_what_an_island_does_not_open():
    await sync_to_async(User.objects.create_user)("bob", password="pw")
    live = await _open("/guarded/", "ws")
    # Neither a sensitive field, nor the page's state, nor the request.
    assert "[bob|||]" in json.dumps(list(live.frames))
    # Only a declared island can be asked for, and only by the declared event.
    await live.send_event("refresh_island", {"name": "__class__"})
    assert (await live.send_event("person"))["type"] == "error"
    # An input in an island's template makes no field writable.
    await live.send_event("update_model", {"field": "secret", "value": "changed"})
    assert "kept" in await _event(live, "show")
    await live.close()


@pytest.mark.asyncio
async def test_a_result_hook_renders_the_page_with_the_island():
    live = await _open("/hooked/", "ws")
    await live.send_event("refresh_island", {"name": "slow"})
    await _until(live, "slow 0")
    assert "island:slow" in json.dumps(list(live.frames))
    assert PAGE == ["Hooked"]
    await live.close()


def test_the_http_fallback_loads_a_lazy_island_with_the_event():
    page = open_live_page("/lazy/")
    loaded = page.post_event("refresh_island", {"name": "slow"})
    assert "slow 0" in loaded.content.decode()
    assert "two" in page.post_event("rename").content.decode()


def test_an_eager_failure_is_the_pages_failure():
    class Broken(LiveView):
        template = "<div dj-root>{{ box }}</div>"

        @island("slow.html")
        def box(self):
            return ["not a dict"]

    view = Broken()
    view.request = RequestFactory().get("/")
    with pytest.raises(TypeError, match="Broken.box must return a dict"):
        view.get_context_data()


def test_declarations_are_checked():
    with pytest.raises(TypeError, match="needs lazy=True"):
        island("a.html", placeholder="b.html")
    with pytest.raises(ValueError, match="above zero"):
        island("a.html", poll=0)
    with pytest.raises(TypeError, match="template"):
        island(lambda self: {})
    with pytest.raises(TypeError, match="plain def"):

        @island("a.html")
        async def box(self): ...

    view = Board()
    assert isinstance(view.groups, BoundIsland) and isinstance(Board.groups, Island)
    with pytest.raises(AttributeError, match="is an island"):
        view.groups = []


def test_inheritance_and_mixins_keep_one_provider_per_name():
    class Extra:
        @island("users.html")
        def extra(self):
            return {}

    class Child(Extra, Board):
        users = state("no longer an island")

        @island("slow.html")
        def groups(self):
            return {"n": "mine"}

    assert list(declared(Child)) == ["groups", "extra"]
    view = Child()
    view.request = RequestFactory().get("/")
    context = view.get_context_data()
    assert "slow mine" in context["groups"]
    assert context["users"] == "no longer an island"


def test_values_are_escaped_and_the_view_is_not_handed_over():
    class Page(LiveView):
        template = "<div dj-root>{{ box }}</div>"
        title = state("hidden")

        @island("users.html")
        def box(self):
            return {"period": "<script>", "users": 1}

        @island("groups.html")
        def other(self):
            return {"groups": [{"name": self.title}]}

    view = Page()
    view.request = RequestFactory().get("/")
    markup = view.get_context_data()["box"]
    assert "&lt;script&gt;" in markup and "<script>" not in markup


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 named partials")
@pytest.mark.parametrize("debug", [True, False])
def test_an_island_can_be_a_part_of_the_pages_file(settings, debug):
    settings.TEMPLATES[0]["OPTIONS"] = {**settings.TEMPLATES[0].get("OPTIONS", {}), "debug": debug}

    class Page(LiveView):
        template_name = "part.html"

        @island("part.html#box")
        def box(self):
            return {"n": "<5"}

    view = Page()
    view.request = RequestFactory().get("/")
    assert "<b>&lt;5</b>" in view.get_context_data()["box"]


def test_an_islands_template_is_part_of_a_live_page_to_the_system_check(tmp_path, settings):
    from python.tests.test_checks_t002_t012_3225 import _ids, _run

    body = '<button dj-click="add">Add</button>'
    assert _ids(_run(tmp_path, settings, "myapp/other.html", body)) == ["djust.T012"]
    island("myapp/_box.html")(lambda self: {})
    assert _ids(_run(tmp_path, settings, "myapp/_box.html", body)) == []
