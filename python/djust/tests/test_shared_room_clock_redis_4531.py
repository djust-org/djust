"""Multi-process Redis-backed SharedRoomClock tests (#4531, ADR-042 Phase 4).

Covers:
1. Deterministic multi-node lease acquisition, monotonic fencing tokens,
   renewal, graceful-stop immediate failover, SIGSTOP/pause fail-stopped
   behavior, Redis outage fail-stopped + recovery, and tenant isolation
   using :class:`InMemoryClockLease` + :class:`ManualClock`.
2. :class:`RedisClockLease` contract against ``fakeredis.FakeRedis``
   (WATCH/MULTI transaction path) including atomic ``fenced_set`` rejection
   of stale leaders.
3. Real multi-process Redis tests against a live ephemeral ``redis-server``
   exercising atomic Lua scripts across two independent OS subprocesses.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time as wall_time
from types import SimpleNamespace

import fakeredis
import pytest

from djust._clock_loops import register_serving_loop
from djust._clock_redis import (
    InMemoryClockLease,
    RedisClockLease,
    resolve_default_clock_redis_url,
)
from djust.clocks import ClockTick, SharedRoomClock, Stop
from djust.tenants.mixin import TenantMixin
from djust.tenants.resolvers import TenantInfo
from djust.testing import DeterministicClockExecutor, ManualClock


class _TenantView(TenantMixin):
    def __init__(self, tenant: str) -> None:
        self._tenant = TenantInfo(tenant)
        self._websocket_session_id = "ws-test"


def _view() -> SimpleNamespace:
    return SimpleNamespace(_websocket_session_id="ws-test")


async def _stop_all(clock: SharedRoomClock, manual: ManualClock) -> None:
    for scope in list(clock.stats()):
        clock.stop(scope)
    await manual.settle()


# ---------------------------------------------------------------------------
# 1. Deterministic multi-node coordination (zero sleeps)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_room_clock_single_leader_and_monotonic_fence():
    register_serving_loop()
    manual = ManualClock()
    lease = InMemoryClockLease(time_source=manual)
    ticks_a: list[ClockTick] = []
    ticks_b: list[ClockTick] = []

    clock_a = SharedRoomClock(
        name="arena",
        interval=0.1,
        step=ticks_a.append,
        lease=lease,
        lease_ttl=2.0,
        renew_interval=0.5,
        takeover_poll=0.2,
        owner_id="pod-a",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    clock_b = SharedRoomClock(
        name="arena",
        interval=0.1,
        step=ticks_b.append,
        lease=lease,
        lease_ttl=2.0,
        renew_interval=0.5,
        takeover_poll=0.2,
        owner_id="pod-b",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    try:
        assert await clock_a.aensure(_view(), "room-1")
        await manual.settle()
        assert await clock_b.aensure(_view(), "room-1")
        await manual.settle()

        # Advance 10 beats (1.0 s): only pod-a steps, with fence=1.
        for _ in range(10):
            await manual.advance(0.1)

        assert len(ticks_a) == 10
        assert len(ticks_b) == 0
        assert {t.fence for t in ticks_a} == {1}
        assert clock_a.stats()["arena:room-1"]["is_leader"] is True
        assert clock_a.stats()["arena:room-1"]["fence"] == 1
        assert clock_b.stats()["arena:room-1"]["is_leader"] is False
        assert clock_b.stats()["arena:room-1"]["fence"] is None

        # Graceful stop on pod-a releases the lease immediately.
        clock_a.stop("arena:room-1")
        await manual.settle()
        assert lease.current_owner("arena:room-1") is None

        # Pod-b acquires on its next takeover poll with fence=2 and steps.
        await manual.advance(0.25)
        for _ in range(5):
            await manual.advance(0.1)

        assert len(ticks_b) >= 4
        assert {t.fence for t in ticks_b} == {2}
        assert clock_b.stats()["arena:room-1"]["is_leader"] is True
        assert clock_b.stats()["arena:room-1"]["fence"] == 2
        # Old fence=1 is now rejected as stale.
        assert not clock_b.check_fence("arena:room-1", 1)
        assert clock_b.check_fence("arena:room-1", 2)
    finally:
        await _stop_all(clock_a, manual)
        await _stop_all(clock_b, manual)


@pytest.mark.asyncio
async def test_shared_room_clock_fail_stopped_on_pause_past_ttl():
    """Simulates SIGSTOP / GC pause longer than lease_ttl: resumed leader NEVER steps."""
    register_serving_loop()
    manual = ManualClock()
    lease = InMemoryClockLease(time_source=manual)
    ticks_a: list[ClockTick] = []

    clock_a = SharedRoomClock(
        name="pause",
        interval=0.1,
        step=ticks_a.append,
        lease=lease,
        lease_ttl=1.0,
        renew_interval=0.3,
        takeover_poll=0.5,
        owner_id="pod-a",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    try:
        assert await clock_a.aensure(_view(), "r1")
        await manual.settle()
        await manual.advance(0.1)
        assert len(ticks_a) == 1

        # Jump local clock past TTL while another pod steals ownership.
        manual.value += 2.0
        other_fence = lease.acquire("pause:r1", "pod-b", 5.0)
        assert other_fence == 2

        # Wake pod-a after the pause: it detects local expiry, drops leadership,
        # and executes ZERO beats under stale fence=1.
        await manual.advance(0.05)
        assert len(ticks_a) == 1
        snap = clock_a.stats()["pause:r1"]
        assert snap["is_leader"] is False
        assert snap["fence"] is None
        assert snap["lease_losses"] >= 1
    finally:
        await _stop_all(clock_a, manual)


@pytest.mark.asyncio
async def test_shared_room_clock_fail_stopped_during_redis_outage_and_recovers():
    """When Redis is unreachable past renewal, no node steps; stepping resumes after recovery."""
    register_serving_loop()
    manual = ManualClock()
    lease = InMemoryClockLease(time_source=manual)
    ticks: list[ClockTick] = []

    clock = SharedRoomClock(
        name="outage",
        interval=0.1,
        step=ticks.append,
        lease=lease,
        lease_ttl=1.0,
        renew_interval=0.3,
        takeover_poll=0.2,
        owner_id="pod-1",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    try:
        assert await clock.aensure(_view(), "room")
        await manual.settle()
        await manual.advance(0.1)
        await manual.advance(0.1)
        assert len(ticks) == 2

        # Redis goes down before renewal window.
        lease.fail_mode = True
        for _ in range(12):
            await manual.advance(0.1)

        # Renewal failed at t=0.3 -> fail-stopped, zero beats during outage.
        steps_during_outage = len(ticks)
        assert clock.stats()["outage:room"]["is_leader"] is False
        assert clock.stats()["outage:room"]["lease_losses"] >= 1

        # Keep advancing while still down -> still zero new steps.
        for _ in range(5):
            await manual.advance(0.1)
        assert len(ticks) == steps_during_outage

        # Redis recovers -> pod reacquires with higher fence and resumes stepping.
        lease.fail_mode = False
        for _ in range(5):
            await manual.advance(0.1)
        assert len(ticks) > steps_during_outage
        assert clock.stats()["outage:room"]["is_leader"] is True
        assert ticks[-1].fence is not None and ticks[-1].fence >= 2
    finally:
        await _stop_all(clock, manual)


@pytest.mark.asyncio
async def test_shared_room_clock_tenant_lease_isolation():
    register_serving_loop()
    manual = ManualClock()
    lease = InMemoryClockLease(time_source=manual)
    seen: list[tuple[str, int | None]] = []

    clock = SharedRoomClock(
        name="game",
        interval=0.1,
        step=lambda t: seen.append((t.scope, t.fence)),
        lease=lease,
        lease_ttl=2.0,
        owner_id="pod-1",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    try:
        assert await clock.aensure(_TenantView("acme"), "lobby")
        assert await clock.aensure(_TenantView("globex"), "lobby")
        await manual.settle()
        await manual.advance(0.1)

        scopes = {s for s, _ in seen}
        assert scopes == {"tenant:acme:game:lobby", "tenant:globex:game:lobby"}
        assert all(f == 1 for _, f in seen)
    finally:
        await _stop_all(clock, manual)


@pytest.mark.asyncio
async def test_shared_room_clock_step_returning_stop_releases_lease():
    register_serving_loop()
    manual = ManualClock()
    lease = InMemoryClockLease(time_source=manual)

    clock = SharedRoomClock(
        name="oneshot",
        interval=0.1,
        step=lambda _t: Stop("match ended"),
        lease=lease,
        lease_ttl=5.0,
        owner_id="pod-1",
        time_source=manual,
        executor=DeterministicClockExecutor(),
        idle_stop=100,
        registry={},
    )
    assert await clock.aensure(_view(), "match-7")
    await manual.settle()
    await manual.advance(0.1)
    assert lease.current_owner("oneshot:match-7") is None
    assert clock.stats()["oneshot:match-7"]["stop_reason"] == "match ended"


def test_shared_room_clock_requires_redis_configuration(settings):
    settings.DJUST_CONFIG = {}
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
    }
    with pytest.raises(ValueError, match="SharedRoomClock requires a Redis backend"):
        SharedRoomClock(name="bad", interval=0.1, step=lambda _: None)


def test_resolve_default_clock_redis_url_precedence(settings):
    settings.CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [("127.0.0.1", 6380)]},
        }
    }
    settings.DJUST_CONFIG = {}
    assert resolve_default_clock_redis_url() == "redis://127.0.0.1:6380/0"

    settings.DJUST_CONFIG = {"PRESENCE_REDIS_URL": "redis://127.0.0.1:6381/1"}
    assert resolve_default_clock_redis_url() == "redis://127.0.0.1:6381/1"

    settings.DJUST_CONFIG = {
        "PRESENCE_REDIS_URL": "redis://127.0.0.1:6381/1",
        "CLOCK_REDIS_URL": "redis://127.0.0.1:6382/2",
    }
    assert resolve_default_clock_redis_url() == "redis://127.0.0.1:6382/2"


# ---------------------------------------------------------------------------
# 2. RedisClockLease contract via fakeredis (WATCH/MULTI fallback)
# ---------------------------------------------------------------------------


def test_redis_clock_lease_fakeredis_acquire_renew_release_and_fencing():
    client = fakeredis.FakeRedis(decode_responses=True)
    lease = RedisClockLease(client=client, key_prefix="test:clock")

    # Owner A acquires -> fence 1
    f1 = lease.acquire("room:alpha", "owner-a", 5.0)
    assert f1 == 1
    assert lease.current_owner("room:alpha") == "owner-a"
    assert lease.current_fence("room:alpha") == 1

    # Re-acquire by same owner is idempotent and keeps fence 1
    assert lease.acquire("room:alpha", "owner-a", 5.0) == 1

    # Owner B cannot acquire while A holds lease
    assert lease.acquire("room:alpha", "owner-b", 5.0) is None

    # Owner B cannot renew or release A's lease
    assert lease.renew("room:alpha", "owner-b", 5.0) is False
    assert lease.release("room:alpha", "owner-b") is False
    assert lease.current_owner("room:alpha") == "owner-a"

    # Owner A renews and writes fenced state
    assert lease.renew("room:alpha", "owner-a", 5.0) is True
    assert lease.fenced_set("room:alpha", f1, "state:alpha", "v1-by-a") is True

    # Owner A releases -> Owner B acquires with strictly higher fence 2
    assert lease.release("room:alpha", "owner-a") is True
    assert lease.current_owner("room:alpha") is None

    f2 = lease.acquire("room:alpha", "owner-b", 5.0)
    assert f2 == 2
    assert lease.check_fence("room:alpha", f1) is False
    assert lease.check_fence("room:alpha", f2) is True

    # Stale write by Owner A with fence=1 is atomically rejected!
    assert lease.fenced_set("room:alpha", f1, "state:alpha", "stale-by-a") is False
    assert client.get("state:alpha") == "v1-by-a"
    # New leader's write with fence=2 succeeds.
    assert lease.fenced_set("room:alpha", f2, "state:alpha", "v2-by-b") is True
    assert client.get("state:alpha") == "v2-by-b"


# ---------------------------------------------------------------------------
# 3. Real multi-process Redis tests against a live redis-server (Lua path)
# ---------------------------------------------------------------------------

_WORKER_SCRIPT = """
import asyncio, json, os, sys, time
import redis
from types import SimpleNamespace
from djust._clock_loops import register_serving_loop
from djust.clocks import SharedRoomClock

redis_url = sys.argv[1]
owner_id = sys.argv[2]
room = sys.argv[3]
run_seconds = float(sys.argv[4])
prefix = sys.argv[5]
state_key = sys.argv[6]

async def main():
    register_serving_loop()
    client = redis.from_url(redis_url, decode_responses=True)
    ticks = []

    def step(tick):
        ticks.append((tick.seq, tick.fence, round(time.time(), 4)))
        clock.lease_backend.fenced_set(tick.scope, tick.fence, state_key, f"{owner_id}:{tick.fence}:{tick.seq}")

    clock = SharedRoomClock(
        name="mp",
        interval=0.05,
        step=step,
        redis_client=client,
        key_prefix=prefix,
        lease_ttl=0.5,
        renew_interval=0.15,
        takeover_poll=0.08,
        owner_id=owner_id,
        idle_stop=30.0,
    )
    view = SimpleNamespace(_websocket_session_id=f"ws-{owner_id}")
    await clock.aensure(view, room)
    await asyncio.sleep(run_seconds)
    clock.stop(clock.scope(view, room))
    await asyncio.sleep(0.05)
    print(json.dumps({
        "owner": owner_id,
        "lua": clock.lease_backend._lua_available,
        "ticks": ticks,
        "stats": clock.stats().get(clock.scope(view, room), {}),
    }))

asyncio.run(main())
"""


@pytest.mark.skipif(shutil.which("redis-server") is None, reason="redis-server not installed")
def test_shared_room_clock_real_multiprocess_redis_lua_failover():
    """Two real OS subprocesses sharing a live redis-server exercise Lua lease failover."""
    import redis

    from tests.integration.multinode.harness import redis_server

    with redis_server() as url:
        client = redis.from_url(url, decode_responses=True)
        lease = RedisClockLease(client=client, key_prefix="mp:lua")
        # Confirm real Redis uses atomic Lua scripts directly.
        f1 = lease.acquire("lua:check", "probe-1", 2.0)
        assert f1 == 1
        assert lease._lua_available is True
        assert lease.renew("lua:check", "probe-1", 2.0) is True
        assert lease.release("lua:check", "probe-1") is True

        env = dict(os.environ)
        prefix = "mp:e2e"
        state_key = "mp:e2e:state"

        # Spawn Worker 1 (runs for 0.65s, then stops gracefully and releases lease).
        p1 = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _WORKER_SCRIPT,
                url,
                "proc-1",
                "room-x",
                "0.65",
                prefix,
                state_key,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        # Wait briefly so Worker 1 reliably acquires fence=1 first.
        deadline = wall_time.monotonic() + 3.0
        while wall_time.monotonic() < deadline and client.get(f"{prefix}:lease:mp:room-x") is None:
            wall_time.sleep(0.02)
        assert client.get(f"{prefix}:lease:mp:room-x") == "proc-1"

        # Spawn Worker 2 while Worker 1 is still active; Worker 2 stays standby
        # until Worker 1 stops, then takes over with fence=2.
        p2 = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _WORKER_SCRIPT,
                url,
                "proc-2",
                "room-x",
                "1.2",
                prefix,
                state_key,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2

        r1 = json.loads(out1.strip().splitlines()[-1])
        r2 = json.loads(out2.strip().splitlines()[-1])

        assert r1["lua"] is True
        assert r2["lua"] is True
        assert len(r1["ticks"]) >= 3
        assert len(r2["ticks"]) >= 3

        # Strictly monotonic fencing tokens across the two OS processes, zero overlap.
        fences_1 = {f for _, f, _ in r1["ticks"]}
        fences_2 = {f for _, f, _ in r2["ticks"]}
        assert fences_1 == {1}
        assert fences_2 == {2}

        last_t1 = max(ts for _, _, ts in r1["ticks"])
        first_t2 = min(ts for _, _, ts in r2["ticks"])
        assert first_t2 >= last_t1 - 0.05

        # Stale fence=1 from proc-1 cannot overwrite proc-2's state.
        e2e_lease = RedisClockLease(client=client, key_prefix=prefix)
        assert e2e_lease.fenced_set("mp:room-x", 1, state_key, "stale") is False
        assert client.get(state_key).startswith("proc-2:2:")
