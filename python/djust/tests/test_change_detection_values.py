"""A changed value is re-rendered whatever its name and type.

Three ways a new value was missed: an app's own ``<list>_count`` was never
reported as changed, a Decimal or date inside a dict was compared by its memory
address (which the next one often reuses), and so was a dependency of
``@computed``.
"""

from __future__ import annotations

import gc
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from djust import LiveView, state
from djust.change_detection import _serial_refs, content_digest, deep_fingerprint
from djust.decorators import computed, event_handler
from djust.tests.test_in_place_mutation_2664 import _mounted


class Row:
    def __init__(self, n):
        self.n = n


class _ValuesView(LiveView):
    template = (
        '<div dj-root dj-view="djust.tests.test_change_detection_values._ValuesView">'
        "<ul>{% for t in todos %}<li>{{ t }}</li>{% endfor %}</ul>"
        "<b>{{ todos_count }} left</b><i>{{ stats.total }}</i><u>{{ month }}</u></div>"
    )
    todos = state(default_factory=list)
    todos_count = state(0)
    paid = state(0, render=False)
    day = state(None, render=False)

    def mount(self, request, **kwargs):
        self.day = date(2026, 12, 23)

    @computed("day")
    def label(self):
        return f"{self.day:%Y-%m}"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(stats={"total": Decimal(self.paid) / 4}, month=self.label)
        return context

    @event_handler()
    def add(self):
        self.todos = [*self.todos, "row"]
        self.todos_count = len(self.todos)

    @event_handler()
    def pay(self):
        self.paid += 1

    @event_handler()
    def previous_month(self):
        self.day = self.day.replace(day=1)
        self.day -= timedelta(days=1)


async def _texts(event, times):
    """The text each of ``times`` events patched, over a real socket."""
    from django.test import override_settings

    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        communicator = await _mounted(f"{__name__}._ValuesView", "/values/")
        seen = []
        for _ in range(times):
            await communicator.send_json_to({"type": "event", "event": event, "params": {}})
            while True:
                frame = await communicator.receive_json_from(timeout=30)
                if frame["type"] in ("render", "noop"):
                    break
            seen.append([p.get("text") for p in frame.get("patches") or []])
        await communicator.disconnect()
        return seen


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_a_count_named_after_a_list_is_updated():
    seen = await _texts("add", 2)
    assert "1 left" in seen[0] and "2 left" in seen[1]


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_a_decimal_in_a_context_dict_is_updated_every_time():
    seen = await _texts("pay", 18)
    assert [texts for texts in seen if len(texts) != 1] == []


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_a_date_assigned_twice_in_one_event_updates_what_is_computed_from_it():
    seen = await _texts("previous_month", 12)
    assert seen[:2] == [["2026-11"], ["2026-10"]]
    assert seen[-1] == ["2025-12"]


STEPS = [
    pytest.param(lambda n: Decimal(n) / 4, id="decimal"),
    pytest.param(lambda n: date(2026, 1, 1) + timedelta(days=n), id="date"),
    pytest.param(lambda n: datetime(2026, 1, 1) + timedelta(seconds=n), id="datetime"),
    pytest.param(lambda n: time(1, n // 60, n % 60), id="time"),
    pytest.param(lambda n: timedelta(seconds=n), id="timedelta"),
    pytest.param(lambda n: uuid.UUID(int=n), id="uuid"),
    pytest.param(Row, id="object"),
]


@pytest.mark.parametrize("make", STEPS)
def test_a_replaced_value_never_has_its_predecessors_fingerprint(make):
    def digest(n):
        return content_digest([{"value": make(n)}])[0]

    seen = [digest(n) for n in range(200)]
    assert all(before != after for before, after in zip(seen, seen[1:]))


@pytest.mark.parametrize("make", STEPS)
def test_computed_follows_a_dependency_assigned_twice(make):
    class View:
        @computed("dep")
        def seen(self):
            return self.dep.n if isinstance(self.dep, Row) else self.dep

    view = View()
    for n in range(100):
        view.dep = None
        view.dep = make(n)
        assert view.seen == (n if make is Row else make(n))


def test_equal_values_have_equal_fingerprints_and_unlike_ones_do_not():
    def fp(value):
        return deep_fingerprint({"v": value})[0]

    assert fp(Decimal("1.50")) == fp(Decimal("1.50"))
    assert fp(uuid.UUID(int=5)) == fp(uuid.UUID(int=5))
    unlike = [
        Decimal("1.5"),
        Decimal("1.50"),
        "1.5",
        date(2026, 1, 1),
        date(2026, 1, 1).toordinal(),
        datetime(2026, 1, 1),
        datetime(2026, 1, 1, fold=1),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 1, tzinfo=timezone(timedelta(hours=1), "CET")),
        time(0, 0),
        timedelta(0),
        uuid.UUID(int=5),
        5,
    ]
    assert len({fp(value) for value in unlike}) == len(unlike)


def test_an_unchanged_object_keeps_its_fingerprint_and_is_not_kept_alive():
    row = Row(1)
    assert deep_fingerprint([row]) == deep_fingerprint([row])
    held = len(_serial_refs)
    del row
    gc.collect()
    assert len(_serial_refs) < held
    # No weak references: still compared, by address.
    assert deep_fingerprint([range(3)])[1] is False
