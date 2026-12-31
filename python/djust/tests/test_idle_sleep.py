"""An open page nothing happens on is packed, and nobody can tell.

``RustLiveView.sleep`` itself is tested in Rust (``crates/djust_live/src/lib.rs``).
These tests are about when it runs, and that a real page goes on afterwards.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from asgiref.sync import sync_to_async
from django.template import engines
from django.urls import include, path

from djust import LiveView, event_handler, sse, state
from djust._internal.transport import idle_sleep as _idle_sleep
from djust.config import config
from djust.islands import island
from djust.push import apush_to_view
from djust.sse import sse_urlpatterns
from djust.testing import open_live_page

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]

VIEWS: list = []
LOADS: list = []


class Table(LiveView):
    template = (
        "<div dj-root><b>{{ n }}</b><table>{% for r in rows %}"
        '<tr id="r{{ r.id }}"><td>{{ r.name }}</td></tr>{% endfor %}</table></div>'
    )
    size = 400
    n = state(0)
    rows = state(default_factory=list)

    def mount(self, request, **kwargs):
        VIEWS.append(self)
        self.rows = [{"id": i, "name": "row %d" % i} for i in range(self.size)]

    @event_handler()
    def bump(self, **kwargs):
        self.n += 1

    @event_handler()
    def swap(self, **kwargs):
        rows = list(self.rows)
        rows[3], rows[200] = rows[200], rows[3]
        rows[7] = {"id": 7, "name": "renamed"}
        self.rows = rows


class WithIsland(Table):
    """``again`` patches the island in place, without a render of the page."""

    template = Table.template.replace("</div>", "{{ total }}</div>")

    @island("total.html")
    def total(self):
        LOADS.append(self)
        return {"loads": sum(view is self for view in LOADS)}

    @event_handler()
    def again(self, **kwargs):
        self.total.refresh()


class Small(Table):
    size = 3


class Child(Table):
    pass


class Parent(LiveView):
    template = (
        "{% load live_tags %}<div dj-root><i>{{ n }}</i>{% live_render '"
        + __name__
        + ".Child' %}</div>"
    )
    n = state(0)

    def mount(self, request, **kwargs):
        VIEWS.append(self)


urlpatterns = [
    path("table/", Table.as_view()),
    path("island/", WithIsland.as_view()),
    path("small/", Small.as_view()),
    path("parent/", Parent.as_view()),
    path("djust/", include(sse_urlpatterns)),
]


@pytest.fixture(autouse=True)
def _setup(settings, monkeypatch, tmp_path):
    (tmp_path / "total.html").write_text("<i>{{ loads }}</i>")
    settings.TEMPLATES = [
        {**entry, "DIRS": [str(tmp_path), *entry.get("DIRS", [])]} for entry in settings.TEMPLATES
    ]
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["*"]
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    monkeypatch.setattr(sse, "_SESSION_LINGER_S", 0)
    monkeypatch.setitem(config._config, _idle_sleep.SETTING, 0.01)
    VIEWS.clear()
    LOADS.clear()
    yield
    engines._engines = {}


async def _open(url, transport="ws"):
    page = await sync_to_async(open_live_page)(url)
    return await (page.connect(timeout=10) if transport == "ws" else page.connect_sse(timeout=10))


async def _ping(live):
    await live.send({"type": "ping"})
    await live.receive(("pong",), timeout=5)
    # The page is packed after the pong; the next answer comes after that.
    await live.send({"type": "ping"})
    await live.receive(("pong",), timeout=5)


async def _idle(live):
    await _ping(live)
    await asyncio.sleep(0.02)
    await _ping(live)


def _patches(frame):
    return {key: frame.get(key) for key in ("type", "patches", "html", "version")}


async def test_an_idle_page_sleeps_and_goes_on_the_same():
    slept, awake = await _open("/table/"), await _open("/table/")
    before = VIEWS[1]._rust_view.retained_bytes()
    held_page = before["total"] - before["state"]
    for event in ("bump", "swap", "bump", "swap"):
        await _idle(slept)
        assert VIEWS[1]._rust_view.sleeping()
        after = VIEWS[1]._rust_view.retained_bytes()
        assert after["vdom"] == 0 and after["last_html"] == 0
        assert after["total"] - after["state"] < held_page / 5
        frame = await slept.send_event(event)
        assert _patches(frame) == _patches(await awake.send_event(event))
        assert frame["patches"]
        assert not VIEWS[1]._rust_view.sleeping()
    await slept.close()
    await awake.close()


async def test_an_island_updates_alone_on_a_page_that_slept():
    slept, awake = await _open("/island/"), await _open("/island/")
    for event in ("again", "bump", "again"):
        await _idle(slept)
        assert VIEWS[1]._rust_view.sleeping()
        frame = await slept.send_event(event)
        assert _patches(frame) == _patches(await awake.send_event(event))
        assert frame["patches"]
    await slept.close()
    await awake.close()


async def test_a_page_in_use_stays_awake(monkeypatch):
    monkeypatch.setitem(config._config, _idle_sleep.SETTING, 30)
    live = await _open("/table/")
    await _idle(live)
    assert not VIEWS[1]._rust_view.sleeping()
    await live.close()


@pytest.mark.parametrize("value", [0, None, False, True, "60", -1])
async def test_it_can_be_turned_off(monkeypatch, value):
    monkeypatch.setitem(config._config, _idle_sleep.SETTING, value)
    live = await _open("/table/")
    await _idle(live)
    assert not VIEWS[1]._rust_view.sleeping()
    await live.close()


async def test_a_small_page_stays_awake():
    live = await _open("/small/")
    await _idle(live)
    assert not VIEWS[1]._rust_view.sleeping()
    await live.close()


async def test_a_page_with_a_view_inside_it_goes_on():
    slept, awake = await _open("/parent/"), await _open("/parent/")
    child, twin = [v for v in VIEWS if type(v) is Child][2::3]
    page = next(v for v in VIEWS[1:] if type(v) is Parent)
    for event in ("bump", "swap", "bump"):
        await _idle(slept)
        assert page._rust_view.sleeping()
        frame = await slept.send_event(event, view_id=child._view_id)
        other = await awake.send_event(event, view_id=twin._view_id)
        assert _patches(frame) == _patches(other)
    await slept.close()
    await awake.close()


async def test_a_page_that_is_busy_is_left_alone():
    live = await _open("/table/")
    lock, view = asyncio.Lock(), VIEWS[1]
    view._rust_view.idle_seconds()
    await asyncio.sleep(0.02)
    async with lock:
        await _idle_sleep.sleep_if_idle(view, lock)
        assert not view._rust_view.sleeping()
    await _idle_sleep.sleep_if_idle(view, lock)
    assert view._rust_view.sleeping()
    await live.close()


async def test_the_page_can_be_asked_for_while_it_sleeps():
    """A client whose patch failed asks for the whole page."""
    live = await _open("/table/")
    await live.send_event("bump")
    await _idle(live)
    await live.send({"type": "request_html"})
    frame = await live.receive(("html_recovery",), timeout=5)
    assert "row 399" in frame["html"] and "<b" in frame["html"]
    await live.close()


async def test_a_push_wakes_it():
    live = await _open("/table/")
    await _idle(live)
    await apush_to_view("%s.Table" % __name__, state={"n": 5})
    frame = await live.receive(("render",), timeout=5)
    assert '"5"' in json.dumps(frame["patches"])
    await live.close()


async def test_sse_sleeps_at_the_keepalive(monkeypatch):
    monkeypatch.setattr(sse, "_KEEPALIVE_TIMEOUT", 0.05)
    live = await _open("/table/", "sse")
    for _ in range(100):
        if VIEWS[1]._rust_view.sleeping():
            break
        await asyncio.sleep(0.02)
    assert VIEWS[1]._rust_view.sleeping()
    frame = await live.send_event("bump")
    assert frame["patches"]
    await live.close()
