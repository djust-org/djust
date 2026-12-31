"""``@cache`` keeps the handler's result on the server (#4501).

The browser used to keep the PATCHES of the first answer and apply them again on
a page that had changed since: "ap", "b", "ap" showed the rows of both searches.
Each test drives a real socket and reads the view the socket mounted.
"""

from __future__ import annotations

import re
from typing import Any, List

import pytest
from django.contrib.auth import get_user_model

from djust import LiveView, state
from djust._internal.transport import handler_cache as _handler_cache
from djust.decorators import background, cache, event_handler

from . import _per_turn_harness as harness
from ._ws_frames import wait_until
from .test_snapshot_reuse import _open

MODULE = __name__
NAMES = ["apple", "apricot", "banana", "blueberry"]

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


class _Base(LiveView):
    exposure_policy = "explicit"

    def _get_context_processors(self):
        return []


class Search(_Base):
    exposure_policy = "explicit"
    template = (
        "<div dj-root><h1>{{ query }}|{{ category }}|{{ clicks }}</h1>"
        "{% for r in results %}<p>{{ r }}</p>{% endfor %}"
        "{% for u in users %}<b>{{ u.username }}</b>{% endfor %}</div>"
    )
    query = state("")
    category = state("")
    clicks = state(0)
    results = state(default_factory=list)
    users = state(None)

    def mount(self, request, **kwargs):
        self._private = None

    def _find(self, value):
        RUNS.append(value)
        self.query = value
        self.results = [n for n in NAMES if n.startswith(value) and self.category in n]

    @event_handler()
    @cache(ttl=300, key_params=["value"])
    def search(self, value: str = "", other: str = ""):
        self._find(value)

    @event_handler()
    @cache(ttl=300)
    def search_all_params(self, value: str = "", other: str = ""):
        self._find(value)

    @event_handler()
    @cache(ttl=300)
    async def asearch(self, value: str = ""):
        self._find(value)

    @event_handler()
    @cache(ttl=300)
    def pushes(self, value: str = ""):
        self._find(value)
        self.push_event("found", {"n": len(self.results)})

    @event_handler()
    @cache(ttl=300)
    def writes(self, value: str = ""):
        self._find(value)
        get_user_model().objects.create(username="made-%d" % len(RUNS))

    @event_handler()
    @cache(ttl=300)
    def streams_rows(self, value: str = ""):
        self._find(value)
        self.stream("rows", [{"id": len(RUNS), "body": value}])

    @event_handler()
    @cache(ttl=300)
    @background
    def later(self, value: str = ""):
        self._find(value)

    @event_handler()
    @cache(ttl=300)
    def fails(self, value: str = ""):
        self._find(value)
        raise ValueError("no")

    @event_handler()
    @cache(ttl=300)
    def in_place(self, value: str = ""):
        RUNS.append(value)
        self.results.append(value)

    @event_handler()
    @cache(ttl=300)
    def find_users(self, value: str = ""):
        RUNS.append(value)
        self.query = value
        self.users = get_user_model().objects.filter(username__startswith=value)

    @event_handler()
    @cache(ttl=300)
    def private(self, value: str = ""):
        RUNS.append(value)
        self._private = [value]
        self.query = "p"

    @event_handler()
    @cache(ttl=300)
    def counts(self, value: str = ""):
        self._find(value)
        self.clicks += 1

    @event_handler()
    def set_category(self, value: str = ""):
        self.category = value

    @event_handler()
    def click(self):
        self.clicks += 1

    @event_handler()
    def clear_results(self):
        self.results.clear()

    @event_handler()
    def add_user(self, value: str = ""):
        get_user_model().objects.create(username=value)


RUNS: List[str] = []


@pytest.fixture(autouse=True)
def _no_runs():
    RUNS.clear()


@pytest.fixture
async def page():
    with harness.ws_settings(MODULE):
        comm, view = await _open(Search)
        try:
            yield comm, view
        finally:
            await comm.disconnect()


async def _send(comm: Any, name: str, *values: str) -> Any:
    frame = None
    for value in values:
        frame = await harness.event(comm, name, {"value": value})
    return frame


def _shown(view: Any) -> List[str]:
    """The rows of the last render: what the next diff is taken against."""
    return re.findall(r"<p[^>]*>([^<]*)</p>", view._rust_view.render())


@pytest.mark.parametrize("name", ["search", "search_all_params", "asearch"])
async def test_a_repeated_search_shows_its_own_rows_without_running(page, name):
    comm, view = page
    frame = await _send(comm, name, "ap", "b", "ap")
    assert RUNS == ["ap", "b"]
    assert view.query == "ap" and view.results == ["apple", "apricot"]
    assert _shown(view) == ["apple", "apricot"]
    # An answer from the server, computed against the page of "b".
    assert frame.get("patches") or frame.get("html")
    # The search after it is right too.
    await _send(comm, name, "b")
    assert RUNS == ["ap", "b"] and _shown(view) == ["banana", "blueberry"]


async def test_the_browser_is_not_told_to_cache():
    with harness.ws_settings(MODULE):
        comm, frame = await harness.mount_view(Search, await harness.new_session_key_async())
        await comm.disconnect()
    assert "cache_config" not in frame


async def test_only_the_key_params_tell_calls_apart(page):
    comm, _view = page
    for other in ("1", "2"):
        await harness.event(comm, "search", {"value": "ap", "other": other})
        await harness.event(comm, "search_all_params", {"value": "ap", "other": other})
        await _send(comm, "search", "b")
    # search: once for "ap", once for "b"; search_all_params: once per "other".
    assert RUNS == ["ap", "ap", "b", "ap"]


async def test_the_result_expires(page, monkeypatch):
    comm, _view = page
    now = [1000.0]
    monkeypatch.setattr(_handler_cache, "_now", lambda: now[0])
    await _send(comm, "search", "ap", "b")
    now[0] += 299
    await _send(comm, "search", "ap")
    assert RUNS == ["ap", "b"]
    now[0] += 2
    await _send(comm, "search", "ap")
    assert RUNS == ["ap", "b", "ap"]


async def test_an_assignment_that_changed_nothing_is_still_put_back(page, monkeypatch):
    """The second run of "ap" finds ``query`` already "ap": its entry must know
    that the handler writes ``query``."""
    comm, view = page
    now = [1000.0]
    monkeypatch.setattr(_handler_cache, "_now", lambda: now[0])
    await _send(comm, "search", "ap")
    now[0] += 301
    await _send(comm, "search", "ap", "b", "ap")
    assert RUNS == ["ap", "ap", "b"]
    assert view.query == "ap" and view.results == ["apple", "apricot"]


async def test_state_the_handler_reads_is_respected(page):
    comm, view = page
    await _send(comm, "search", "ap")
    await _send(comm, "set_category", "ric")
    await _send(comm, "search", "ap")
    assert RUNS == ["ap", "ap"] and view.results == ["apricot"]


async def test_other_state_is_not_rolled_back(page):
    comm, view = page
    await _send(comm, "search", "ap")
    await harness.event(comm, "click")
    await _send(comm, "search", "ap")
    assert view.clicks == 1


async def test_a_counter_in_the_handler_counts_its_runs(page):
    comm, view = page
    await _send(comm, "counts", "ap", "b", "ap")
    assert view.clicks == len(RUNS) == 2 and view.query == "ap"
    await harness.event(comm, "click")
    await _send(comm, "counts", "b")
    assert view.clicks == 3 and view.query == "b" and len(RUNS) == 2


async def test_only_a_pure_accumulator_is_left_alone():
    def handler(self):
        self.runs += 1
        self.rows = []
        self.rows += [1]
        self.total = self.total + 1
        self.items[0] += 1

    assert _handler_cache._augmented(handler) == {"runs"}


async def test_changing_the_shown_rows_does_not_change_the_kept_ones(page):
    comm, view = page
    await _send(comm, "search", "ap")
    await harness.event(comm, "clear_results")
    await _send(comm, "search", "ap")
    assert view.results == ["apple", "apricot"]
    await harness.event(comm, "clear_results")  # the copy that was put back
    await _send(comm, "search", "ap")
    assert view.results == ["apple", "apricot"] and RUNS == ["ap"]


async def test_private_state_is_put_back(page):
    comm, view = page
    await _send(comm, "private", "a", "b", "a")
    assert view._private == ["a"] and RUNS == ["a", "b"]


@pytest.mark.parametrize("name", ["pushes", "writes", "streams_rows", "later", "fails"])
async def test_a_handler_that_does_more_runs_every_time(page, name):
    comm, _view = page
    for count in (1, 2, 3):
        await harness.event_frames(comm, name, {"value": "ap"})
        await wait_until(lambda: len(RUNS) == count, what="the handler to run")


async def test_a_write_drops_the_results(page):
    comm, view = page
    await _send(comm, "add_user", "ann")
    await _send(comm, "find_users", "a", "z", "a")
    assert RUNS == ["a", "z"]
    await _send(comm, "add_user", "abe")
    await _send(comm, "find_users", "z", "a")
    assert RUNS == ["a", "z", "z", "a"]
    assert re.findall(r"<b[^>]*>(\w+)</b>", view._rust_view.render()) == ["ann", "abe"]


async def test_the_rows_of_a_queryset_are_not_fetched_again(page, monkeypatch):
    comm, _view = page
    await _send(comm, "add_user", "ann")
    await _send(comm, "find_users", "a", "z")
    fetched: List[str] = []
    from djust._internal.state import held_rows as _held_rows

    real = _held_rows.statement_tables
    monkeypatch.setattr(
        _held_rows, "statement_tables", lambda sql: (fetched.append(str(sql)), real(sql))[1]
    )
    await _send(comm, "find_users", "a")
    assert [sql for sql in fetched if "LIKE" in sql] == []


async def test_the_number_of_results_is_bounded(page, monkeypatch):
    comm, view = page
    monkeypatch.setattr(_handler_cache, "MAX_ENTRIES", 2)
    await _send(comm, "search", "a", "b", "a", "c")  # "b" was used longest ago
    assert len(view.__dict__[_handler_cache.CACHE_ATTR]) == 2
    await _send(comm, "search", "a")
    assert RUNS == ["a", "b", "c"]
    await _send(comm, "search", "b")
    assert RUNS == ["a", "b", "c", "b"]


async def test_two_tabs_share_nothing():
    with harness.ws_settings(MODULE):
        for _ in range(2):
            comm, _view = await _open(Search)
            await _send(comm, "search", "ap")
            await comm.disconnect()
    assert RUNS == ["ap", "ap"]
