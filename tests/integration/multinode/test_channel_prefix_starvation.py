"""Framework channels must not starve the WebSockets of a process on Redis.

``channels_redis`` receives for every channel of a layer under one lock: a
receiver holding it buffers what arrives for channels of its OWN prefix and
never reads another's. A framework channel opened with its own prefix therefore
stopped group pushes to the WebSocket consumers (``specific.*``) of the process.
The in-memory layer has no such lock, so only a real Redis shows it.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from tests.integration.multinode import conftest as multinode
from tests.integration.multinode.harness import redis_server

PACKAGE = Path(__file__).resolve().parents[3] / "python" / "djust"


def test_no_framework_channel_names_a_prefix_of_its_own():
    calls = {
        path.relative_to(PACKAGE).as_posix(): re.findall(r"\.new_channel\((.*?)\)", text)
        for path in PACKAGE.rglob("*.py")
        if "tests" not in path.parts and "new_channel(" in (text := path.read_text("utf-8"))
    }
    assert {"_internal/state/live_queries.py", "_internal/transport/sse_channels.py"} <= set(calls)
    named = {name: args for name, args in calls.items() if any(args)}
    assert not named, "a prefix of its own starves the process's WebSockets on Redis: %s" % named


async def _websocket_pushes_received(layer, join) -> int:
    """How many of 8 pushes a WebSocket's channel gets while ``join``'s receiver waits."""
    websocket = await layer.new_channel()
    received = []

    async def consume():
        while True:
            received.append(await layer.receive(websocket))

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    stop = await join(layer)
    try:
        await asyncio.sleep(0.1)
        for n in range(8):
            await layer.send(websocket, {"type": "push", "n": n})
            await asyncio.sleep(0.05)
        for _ in range(100):
            if len(received) == 8:
                break
            await asyncio.sleep(0.05)
    finally:
        consumer.cancel()
        await stop()
    return len(received)


async def _join_live_queries(layer):
    from djust._internal.state.live_queries import _Listener

    listener = _Listener(layer)

    async def stop():
        listener._task.cancel()
        await asyncio.gather(listener._task, return_exceptions=True)

    return stop


async def _join_sse(layer):
    from djust._internal.transport.sse_channels import SSEChannelMember

    member = SSEChannelMember.__new__(SSEChannelMember)
    channel = None

    class Recorder:
        async def new_channel(self, *args, **kwargs):
            nonlocal channel
            channel = await layer.new_channel(*args, **kwargs)
            raise _Named

    class _Named(Exception):
        pass

    member.channel_layer, member.channel_name, member._released = Recorder(), None, False
    with pytest.raises(_Named):
        await member.attach(None)
    task = asyncio.create_task(layer.receive(channel))

    async def stop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    return stop


@pytest.mark.parametrize("join", [_join_live_queries, _join_sse])
def test_a_framework_receiver_does_not_stop_websocket_pushes(join):
    multinode._need_redis()
    from channels_redis.core import RedisChannelLayer

    async def run(url):
        layer = RedisChannelLayer(hosts=[url])
        try:
            return await _websocket_pushes_received(layer, join)
        finally:
            await layer.flush()
            await layer.close_pools()

    with redis_server() as url:
        assert asyncio.run(run(url)) == 8
