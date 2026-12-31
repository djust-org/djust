"""``tick_every`` is in seconds; the 1.x ``tick_interval``, in milliseconds, is refused."""

import asyncio

import pytest
from django.core.exceptions import ImproperlyConfigured

from djust import LiveView
from djust._removed_settings import upgrade_inspection
from djust.runtime import maybe_start_tick_task


def test_a_view_that_sets_tick_interval_is_refused_with_the_new_spelling():
    with pytest.raises(ImproperlyConfigured) as refused:

        class Clock(LiveView):
            template = "<div dj-root></div>"
            tick_interval = 2000

    message = str(refused.value)
    assert "Clock" in message
    assert "tick_every, in seconds" in message


def test_the_upgrade_command_can_still_read_a_view_with_tick_interval():
    with upgrade_inspection():

        class Clock(LiveView):
            template = "<div dj-root></div>"
            tick_interval = 2000

    with pytest.raises(ImproperlyConfigured, match="tick_every"):
        Clock()


@pytest.mark.asyncio
async def test_the_declared_seconds_reach_the_tick_loop_unconverted():
    class Clock(LiveView):
        template = "<div dj-root></div>"
        tick_every = 1.5

        def handle_tick(self):
            pass

    class Consumer:
        seen = None

        async def _run_tick(self, interval):
            self.seen = interval

    consumer = Consumer()
    assert maybe_start_tick_task(consumer, Clock) is True
    await consumer._tick_task
    assert consumer.seen == 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module, owner",
    [("websocket", "LiveViewConsumer"), ("_internal.transport.runtime_async", None)],
)
async def test_each_tick_loop_sleeps_that_many_seconds(module, owner, monkeypatch):
    import importlib
    import inspect

    mod = importlib.import_module("djust." + module)
    cls = (
        getattr(mod, owner)
        if owner
        else next(
            c
            for _, c in inspect.getmembers(mod, inspect.isclass)
            if "_run_tick" in vars(c) and c.__module__ == mod.__name__
        )
    )
    slept = []

    class Stop(Exception):
        pass

    async def sleep(seconds):
        slept.append(seconds)
        raise Stop

    monkeypatch.setattr(asyncio, "sleep", sleep)
    consumer = cls.__new__(cls)
    consumer.view_instance = object()
    with pytest.raises(Stop):
        await cls._run_tick(consumer, 1.5)
    assert slept == [1.5]
