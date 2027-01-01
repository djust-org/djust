"""Multi-process Redis lease and monotonic fencing backend for :class:`~djust.clocks.SharedRoomClock` (#4531).

Implements ADR-042 Phase 4 distributed ownership:

- :class:`RedisClockLease` acquires, renews, and releases per-scope leases with
  strictly monotonic fencing tokens using atomic Redis Lua scripts (with a
  ``WATCH``/``MULTI`` fallback when running against ``fakeredis`` without Lua).
- :class:`InMemoryClockLease` provides the identical contract in-process for
  deterministic multi-node unit tests using :class:`~djust.testing.ManualClock`.

Redis is imported lazily inside :class:`RedisClockLease` so importing
``djust`` or ``djust.clocks`` never eagerly loads the optional ``redis``
package.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional, Protocol, Tuple, runtime_checkable

logger = logging.getLogger(__name__)

# Atomic Lua scripts for Redis-backed lease ownership + monotonic fencing.
#
# KEYS[1] = lease key  (value: owner_id, PX = ttl_ms)
# KEYS[2] = fence key  (value: monotonically increasing integer; never deleted on release)
# ARGV[1] = owner_id
# ARGV[2] = ttl_ms

_ACQUIRE_LUA = """
local cur = redis.call('GET', KEYS[1])
if not cur then
    redis.call('SET', KEYS[1], ARGV[1], 'PX', tonumber(ARGV[2]))
    local fence = redis.call('INCR', KEYS[2])
    return fence
elseif cur == ARGV[1] then
    redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
    local fence = tonumber(redis.call('GET', KEYS[2]) or '0')
    if fence < 1 then
        fence = redis.call('INCR', KEYS[2])
    end
    return fence
end
return 0
"""

_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
    return 1
end
return 0
"""

_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return 1
end
return 0
"""

# Atomic fenced write helper: writes ARGV[2] to KEYS[2] only when ARGV[1]
# (the caller's fence token) is >= the authoritative fence counter at KEYS[1].
_FENCED_SET_LUA = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local token = tonumber(ARGV[1])
if token >= cur and token > 0 then
    redis.call('SET', KEYS[2], ARGV[2])
    return 1
end
return 0
"""


@runtime_checkable
class ClockLeaseBackend(Protocol):
    """Contract for distributed clock lease ownership with monotonic fencing."""

    def acquire(self, scope: str, owner_id: str, ttl_seconds: float) -> Optional[int]:
        """Acquire or confirm ownership of ``scope``; return monotonic fence int or ``None``."""
        ...

    def renew(self, scope: str, owner_id: str, ttl_seconds: float) -> bool:
        """Extend the lease TTL if ``owner_id`` still owns ``scope``."""
        ...

    def release(self, scope: str, owner_id: str) -> bool:
        """Release ``scope`` immediately if ``owner_id`` still owns it."""
        ...

    def current_fence(self, scope: str) -> int:
        """Return the latest monotonic fencing token issued for ``scope`` (0 if none)."""
        ...

    def check_fence(self, scope: str, fence: int) -> bool:
        """Return ``True`` iff ``fence`` is still authoritative (not superseded)."""
        ...

    def read_control(self, scope: str, ttl_seconds: float) -> Dict[str, Any]:
        """The room's shared requests, kept for another ``ttl_seconds``.

        Keys, each only when set: ``paused`` (bool), ``interval`` (float),
        ``stop`` (a token, new for each stop request) and ``stop_reason``.
        """
        ...

    def write_control(self, scope: str, changes: Dict[str, Any], ttl_seconds: float) -> None:
        """Merge ``changes`` into the shared requests; a stop clears the others."""
        ...


def _is_lua_unsupported(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "unknown command" in msg and ("eval" in msg or "evalsha" in msg)


#: Seconds a lease call waits for Redis. Without a limit, a server that accepts
#: connections but never answers would hold a clock worker thread for good.
REDIS_TIMEOUT = 2.0


def _control_to_wire(changes: Dict[str, Any]) -> Dict[str, str]:
    wire: Dict[str, str] = {}
    if "paused" in changes:
        wire["paused"] = "1" if changes["paused"] else "0"
    if "interval" in changes:
        wire["interval"] = repr(float(changes["interval"]))
    for name in ("stop", "stop_reason"):
        if name in changes:
            wire[name] = str(changes[name])
    return wire


def _control_from_wire(wire: Dict[str, str]) -> Dict[str, Any]:
    state: Dict[str, Any] = {k: wire[k] for k in ("stop", "stop_reason") if k in wire}
    if "paused" in wire:
        state["paused"] = wire["paused"] == "1"
    if "interval" in wire:
        state["interval"] = float(wire["interval"])
    return state


def _ttl_ms(ttl_seconds: float) -> int:
    ms = int(round(ttl_seconds * 1000.0))
    return max(50, ms)


class RedisClockLease:
    """Redis-backed distributed lease and monotonic fencing backend.

    Uses atomic Lua scripts on Redis servers (single round trip, zero race
    windows) and transparently falls back to ``WATCH``/``MULTI`` transactions
    when tested against ``fakeredis`` without ``lupa``.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        *,
        client: Any = None,
        key_prefix: str = "djust:clock",
    ) -> None:
        if client is None and not redis_url:
            raise ValueError("RedisClockLease requires either redis_url or client")
        self._key_prefix = key_prefix.rstrip(":")
        if client is not None:
            self._client = client
        else:
            try:
                import redis as redis_lib
                from redis.backoff import NoBackoff
                from redis.retry import Retry
            except ImportError as exc:
                raise ImportError(
                    "redis is required for RedisClockLease / SharedRoomClock. "
                    "Install with: pip install redis"
                ) from exc
            self._client = redis_lib.from_url(
                str(redis_url),
                decode_responses=True,
                socket_timeout=REDIS_TIMEOUT,
                socket_connect_timeout=REDIS_TIMEOUT,
                # One try: the clock asks again at its next poll.
                retry=Retry(NoBackoff(), 0),
            )
        self._lua_available: Optional[bool] = None
        self._acquire_script: Any = None
        self._renew_script: Any = None
        self._release_script: Any = None
        self._fenced_set_script: Any = None
        self._lock = threading.Lock()

    def _lease_key(self, scope: str) -> str:
        return f"{self._key_prefix}:lease:{scope}"

    def _fence_key(self, scope: str) -> str:
        return f"{self._key_prefix}:fence:{scope}"

    def _ensure_scripts(self) -> bool:
        if self._lua_available is not None:
            return self._lua_available
        with self._lock:
            if self._lua_available is not None:
                return self._lua_available
            if hasattr(self._client, "register_script"):
                self._acquire_script = self._client.register_script(_ACQUIRE_LUA)
                self._renew_script = self._client.register_script(_RENEW_LUA)
                self._release_script = self._client.register_script(_RELEASE_LUA)
                self._fenced_set_script = self._client.register_script(_FENCED_SET_LUA)
                self._lua_available = True
            else:
                self._lua_available = False
            return self._lua_available

    @staticmethod
    def _decode(raw: Any) -> Optional[str]:
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw)

    def acquire(self, scope: str, owner_id: str, ttl_seconds: float) -> Optional[int]:
        lease_key = self._lease_key(scope)
        fence_key = self._fence_key(scope)
        ttl = _ttl_ms(ttl_seconds)
        if self._ensure_scripts():
            try:
                res = int(self._acquire_script(keys=[lease_key, fence_key], args=[owner_id, ttl]))
                return res if res > 0 else None
            except Exception as exc:
                if not _is_lua_unsupported(exc):
                    raise
                self._lua_available = False
        return self._acquire_watch(lease_key, fence_key, owner_id, ttl)

    def _acquire_watch(
        self, lease_key: str, fence_key: str, owner_id: str, ttl_ms: int
    ) -> Optional[int]:
        from redis.exceptions import WatchError

        for _ in range(8):
            pipe = self._client.pipeline(transaction=True)
            try:
                pipe.watch(lease_key, fence_key)
                cur = self._decode(pipe.get(lease_key))
                if cur is None:
                    pipe.multi()
                    pipe.set(lease_key, owner_id, px=ttl_ms)
                    pipe.incr(fence_key)
                    results = pipe.execute()
                    return int(results[-1])
                if cur == owner_id:
                    cur_fence = int(self._decode(pipe.get(fence_key)) or "0")
                    pipe.multi()
                    pipe.pexpire(lease_key, ttl_ms)
                    if cur_fence < 1:
                        pipe.incr(fence_key)
                        results = pipe.execute()
                        return int(results[-1])
                    pipe.execute()
                    return cur_fence
                pipe.unwatch()
                return None
            except WatchError:
                continue
            finally:
                pipe.reset()
        return None

    def renew(self, scope: str, owner_id: str, ttl_seconds: float) -> bool:
        lease_key = self._lease_key(scope)
        ttl = _ttl_ms(ttl_seconds)
        if self._ensure_scripts():
            try:
                return bool(int(self._renew_script(keys=[lease_key], args=[owner_id, ttl])))
            except Exception as exc:
                if not _is_lua_unsupported(exc):
                    raise
                self._lua_available = False
        return self._renew_watch(lease_key, owner_id, ttl)

    def _renew_watch(self, lease_key: str, owner_id: str, ttl_ms: int) -> bool:
        from redis.exceptions import WatchError

        for _ in range(8):
            pipe = self._client.pipeline(transaction=True)
            try:
                pipe.watch(lease_key)
                cur = self._decode(pipe.get(lease_key))
                if cur != owner_id:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.pexpire(lease_key, ttl_ms)
                pipe.execute()
                return True
            except WatchError:
                continue
            finally:
                pipe.reset()
        return False

    def release(self, scope: str, owner_id: str) -> bool:
        lease_key = self._lease_key(scope)
        if self._ensure_scripts():
            try:
                return bool(int(self._release_script(keys=[lease_key], args=[owner_id])))
            except Exception as exc:
                if not _is_lua_unsupported(exc):
                    raise
                self._lua_available = False
        return self._release_watch(lease_key, owner_id)

    def _release_watch(self, lease_key: str, owner_id: str) -> bool:
        from redis.exceptions import WatchError

        for _ in range(8):
            pipe = self._client.pipeline(transaction=True)
            try:
                pipe.watch(lease_key)
                cur = self._decode(pipe.get(lease_key))
                if cur != owner_id:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.delete(lease_key)
                pipe.execute()
                return True
            except WatchError:
                continue
            finally:
                pipe.reset()
        return False

    def current_fence(self, scope: str) -> int:
        raw = self._decode(self._client.get(self._fence_key(scope)))
        return int(raw) if raw else 0

    def check_fence(self, scope: str, fence: int) -> bool:
        if fence < 1:
            return False
        return fence >= self.current_fence(scope)

    def fenced_set(self, scope: str, fence: int, state_key: str, value: str) -> bool:
        """Atomically write ``value`` to ``state_key`` only if ``fence`` is still current.

        Demonstrates and enforces fencing-token safety: a stale leader whose
        lease expired before its step completed cannot overwrite state written
        by the new leader.
        """
        fence_key = self._fence_key(scope)
        if self._ensure_scripts():
            try:
                return bool(
                    int(self._fenced_set_script(keys=[fence_key, state_key], args=[fence, value]))
                )
            except Exception as exc:
                if not _is_lua_unsupported(exc):
                    raise
                self._lua_available = False
        from redis.exceptions import WatchError

        for _ in range(8):
            pipe = self._client.pipeline(transaction=True)
            try:
                pipe.watch(fence_key, state_key)
                cur = int(self._decode(pipe.get(fence_key)) or "0")
                if fence < cur or fence < 1:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.set(state_key, value)
                pipe.execute()
                return True
            except WatchError:
                continue
            finally:
                pipe.reset()
        return False

    def _control_key(self, scope: str) -> str:
        return f"{self._key_prefix}:control:{scope}"

    def read_control(self, scope: str, ttl_seconds: float) -> Dict[str, Any]:
        key = self._control_key(scope)
        pipe = self._client.pipeline(transaction=True)
        pipe.hgetall(key)
        pipe.pexpire(key, _ttl_ms(ttl_seconds))
        raw = pipe.execute()[0]
        return _control_from_wire(
            {str(self._decode(k)): str(self._decode(v)) for k, v in raw.items()}
        )

    def write_control(self, scope: str, changes: Dict[str, Any], ttl_seconds: float) -> None:
        key = self._control_key(scope)
        pipe = self._client.pipeline(transaction=True)
        if "stop" in changes:
            pipe.delete(key)
        pipe.hset(key, mapping=_control_to_wire(changes))
        pipe.pexpire(key, _ttl_ms(ttl_seconds))
        pipe.execute()

    def current_owner(self, scope: str) -> Optional[str]:
        """Return the ``owner_id`` currently holding ``scope``, or ``None``."""
        return self._decode(self._client.get(self._lease_key(scope)))


class InMemoryClockLease:
    """Thread-safe in-memory :class:`ClockLeaseBackend` for deterministic tests.

    Accepts an injected ``time_source`` (e.g. :class:`~djust.testing.ManualClock`)
    and a ``fail_mode`` toggle to test failover, ``SIGSTOP`` pauses, and Redis
    outages with zero wall-clock sleeps.
    """

    def __init__(self, *, time_source: Any = None) -> None:
        self._time = time_source
        self._lock = threading.Lock()
        self._leases: Dict[str, Tuple[str, float]] = {}  # scope -> (owner_id, expires_at)
        self._fences: Dict[str, int] = {}
        self._controls: Dict[str, Tuple[Dict[str, Any], float]] = {}  # scope -> (state, expires_at)
        self.fail_mode: bool = False

    def _now(self) -> float:
        if self._time is not None:
            return float(self._time.now())
        return time.monotonic()

    def _check_available(self) -> None:
        if self.fail_mode:
            raise ConnectionError("Clock lease store unavailable")

    def acquire(self, scope: str, owner_id: str, ttl_seconds: float) -> Optional[int]:
        self._check_available()
        now = self._now()
        with self._lock:
            entry = self._leases.get(scope)
            if entry is None or entry[1] <= now:
                fence = self._fences.get(scope, 0) + 1
                self._fences[scope] = fence
                self._leases[scope] = (owner_id, now + ttl_seconds)
                return fence
            if entry[0] == owner_id:
                self._leases[scope] = (owner_id, now + ttl_seconds)
                fence = self._fences.get(scope, 1)
                self._fences[scope] = fence
                return fence
            return None

    def renew(self, scope: str, owner_id: str, ttl_seconds: float) -> bool:
        self._check_available()
        now = self._now()
        with self._lock:
            entry = self._leases.get(scope)
            if entry is None or entry[1] <= now or entry[0] != owner_id:
                return False
            self._leases[scope] = (owner_id, now + ttl_seconds)
            return True

    def release(self, scope: str, owner_id: str) -> bool:
        self._check_available()
        with self._lock:
            entry = self._leases.get(scope)
            if entry is not None and entry[0] == owner_id:
                del self._leases[scope]
                return True
            return False

    def current_fence(self, scope: str) -> int:
        self._check_available()
        with self._lock:
            return self._fences.get(scope, 0)

    def check_fence(self, scope: str, fence: int) -> bool:
        if fence < 1:
            return False
        return fence >= self.current_fence(scope)

    def read_control(self, scope: str, ttl_seconds: float) -> Dict[str, Any]:
        self._check_available()
        now = self._now()
        with self._lock:
            state, expires_at = self._controls.get(scope, ({}, now))
            if expires_at <= now:
                self._controls.pop(scope, None)
                return {}
            self._controls[scope] = (state, now + ttl_seconds)
            return dict(state)

    def write_control(self, scope: str, changes: Dict[str, Any], ttl_seconds: float) -> None:
        self._check_available()
        now = self._now()
        with self._lock:
            state, expires_at = self._controls.get(scope, ({}, now))
            kept = {} if "stop" in changes or expires_at <= now else state
            self._controls[scope] = ({**kept, **changes}, now + ttl_seconds)

    def current_owner(self, scope: str) -> Optional[str]:
        self._check_available()
        now = self._now()
        with self._lock:
            entry = self._leases.get(scope)
            if entry is None or entry[1] <= now:
                return None
            return entry[0]


def resolve_default_clock_redis_url() -> Optional[str]:
    """Resolve the default Redis URL for :class:`SharedRoomClock` from Django settings.

    Precedence:
      1. ``DJUST_CONFIG["CLOCK_REDIS_URL"]``
      2. ``DJUST_CONFIG["PRESENCE_REDIS_URL"]``
      3. ``DJUST_CONFIG["REDIS_URL"]``
      4. ``CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]`` (string URL or ``(host, port)``)
    """
    from django.conf import settings

    djust_cfg = getattr(settings, "DJUST_CONFIG", None) or {}
    val = (
        djust_cfg.get("CLOCK_REDIS_URL")
        or djust_cfg.get("PRESENCE_REDIS_URL")
        or djust_cfg.get("REDIS_URL")
    )
    if isinstance(val, str) and val.strip():
        return val.strip()

    layers = getattr(settings, "CHANNEL_LAYERS", None) or {}
    default_layer = layers.get("default") if isinstance(layers, dict) else None
    if isinstance(default_layer, dict):
        config = default_layer.get("CONFIG") or {}
        hosts = config.get("hosts") if isinstance(config, dict) else None
        if isinstance(hosts, (list, tuple)) and hosts:
            first = hosts[0]
            if isinstance(first, str) and first.startswith(("redis://", "rediss://", "unix://")):
                return first
            if isinstance(first, (list, tuple)) and len(first) >= 2:
                return f"redis://{first[0]}:{first[1]}/0"
            if isinstance(first, dict):
                addr = first.get("address")
                if isinstance(addr, str) and addr.startswith(("redis://", "rediss://", "unix://")):
                    return addr
    return None


__all__ = [
    "ClockLeaseBackend",
    "InMemoryClockLease",
    "RedisClockLease",
    "resolve_default_clock_redis_url",
]
