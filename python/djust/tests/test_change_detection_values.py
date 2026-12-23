"""A changed value is re-rendered whatever its name and type.

Three ways a new value was missed: an app's own ``<list>_count`` was never
reported as changed, a Decimal or date inside a dict was compared by its memory
address (which the next one often reuses), and so was a dependency of
``@computed``.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from djust import LiveView, state
from djust.decorators import computed, event_handler
from djust.tests.test_in_place_mutation_2664 import _mounted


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
