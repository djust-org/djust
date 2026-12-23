"""
Per-handler and per-turn timing samples + aggregation.

Handler samples are populated by LiveViewConsumer at every handler
invocation (sync or async, view-level or component-level). Turn samples
are populated by ``djust.turns.run_turn`` for every turn (ADR-044 D9): one
sample per (kind, source, transport, view class). The MCP reads aggregated
percentiles via /_djust/observability/handler_timings/ and
/_djust/observability/turn_timings/.
"""

from __future__ import annotations

import statistics
import threading
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Tuple

_MAX_SAMPLES_PER_HANDLER = 100

# Map (view_class, handler_name) → deque of (timestamp_ms, duration_ms).
_samples: "defaultdict[Tuple[str, str], deque[Tuple[int, float]]]" = defaultdict(
    lambda: deque(maxlen=_MAX_SAMPLES_PER_HANDLER)
)
_lock = threading.Lock()


def record_handler_timing(view_class: str, handler_name: str, duration_ms: float) -> None:
    """Push a single handler execution sample onto the rolling window."""
    import time

    ts = int(time.time() * 1000)
    with _lock:
        _samples[(view_class, handler_name)].append((ts, float(duration_ms)))


# Map (kind, source, transport, view_class) -> deque of (timestamp_ms, duration_ms).
_turn_samples: "defaultdict[Tuple[str, str, str, str], deque[Tuple[int, float]]]" = defaultdict(
    lambda: deque(maxlen=_MAX_SAMPLES_PER_HANDLER)
)


def record_turn_timing(
    kind: str, source: str, transport: str, view_class: str, duration_ms: float
) -> None:
    """Push one turn's duration (middleware + turn body) onto the rolling window."""
    import time

    ts = int(time.time() * 1000)
    with _lock:
        _turn_samples[(kind, source, transport, view_class)].append((ts, float(duration_ms)))


class _PhaseTotals:
    """The sums behind the ``phases`` split of one ``turn_timings`` row."""

    __slots__ = ("turns", "phases", "query_ms", "query_count")

    def __init__(self) -> None:
        self.turns = 0
        self.phases: Dict[str, float] = {}
        self.query_ms = 0.0
        self.query_count = 0


# Map (kind, source, transport, view_class) -> its traced turns' phase sums.
_turn_phases: Dict[Tuple[str, str, str, str], _PhaseTotals] = {}


def record_turn_phases(
    kind: str,
    source: str,
    transport: str,
    view_class: str,
    phases: Dict[str, float],
    query_ms: float,
    query_count: int,
) -> None:
    """Add one traced turn's phases (``djust.observability.tracing``)."""
    with _lock:
        totals = _turn_phases.setdefault((kind, source, transport, view_class), _PhaseTotals())
        totals.turns += 1
        totals.query_ms += query_ms
        totals.query_count += query_count
        for name, ms in phases.items():
            totals.phases[name] = totals.phases.get(name, 0.0) + ms


def _phase_fields(totals: _PhaseTotals) -> Dict[str, Any]:
    turns = totals.turns
    return {
        "traced_turns": turns,
        "phases_avg_ms": {n: +round(ms / turns, 3) for n, ms in totals.phases.items()},
        "db_avg_ms": +round(totals.query_ms / turns, 3),
        "db_avg_queries": +round(totals.query_count / turns, 2),
    }


def _percentile(values: List[float], pct: float) -> float:
    """Return the approximate pct (0..100) percentile. Uses linear
    interpolation between sorted samples — matches numpy's 'linear'
    default. Empty list → 0.0.
    """
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    frac = k - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def get_timing_stats(
    handler_name: Optional[str] = None,
    since_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Aggregate samples into per-handler stats.

    Args:
        handler_name: If set, only return stats for handlers with this
            exact name. Otherwise return one row per (view_class,
            handler_name) pair seen.
        since_ms: If set, only include samples with timestamp > since_ms.
    """
    with _lock:
        snapshot = {k: list(v) for k, v in _samples.items()}

    rows: List[Dict[str, Any]] = []
    for (view_class, h_name), sample_list in snapshot.items():
        if handler_name and h_name != handler_name:
            continue
        durations = [d for (ts, d) in sample_list if since_ms is None or ts > since_ms]
        if not durations:
            continue
        rows.append(
            {
                "view_class": view_class,
                "handler_name": h_name,
                "count": len(durations),
                "min_ms": +round(min(durations), 3),
                "max_ms": +round(max(durations), 3),
                "avg_ms": +round(statistics.fmean(durations), 3),
                "p50_ms": +round(_percentile(durations, 50), 3),
                "p90_ms": +round(_percentile(durations, 90), 3),
                "p99_ms": +round(_percentile(durations, 99), 3),
            }
        )
    # Slowest p90 first — surfaces the most-suspicious handlers.
    rows.sort(key=lambda r: r["p90_ms"], reverse=True)
    return rows


def get_turn_timing_stats(
    kind: Optional[str] = None,
    since_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Aggregate turn samples into one row per (kind, source, transport, view class).

    Args:
        kind: If set, only rows for this turn kind (``"event"``, ``"push"``, ...).
        since_ms: If set, only include samples with timestamp > since_ms.

    A row for turns traced with ``LIVEVIEW_CONFIG["tracing"]`` also has
    ``traced_turns``, ``phases_avg_ms``, ``db_avg_ms`` and ``db_avg_queries``:
    means over every traced turn since the process started (not ``since_ms``).
    """
    with _lock:
        snapshot = {k: list(v) for k, v in _turn_samples.items()}
        split = {k: _phase_fields(v) for k, v in _turn_phases.items()}

    rows: List[Dict[str, Any]] = []
    for (t_kind, source, transport, view_class), sample_list in snapshot.items():
        if kind and t_kind != kind:
            continue
        durations = [d for (ts, d) in sample_list if since_ms is None or ts > since_ms]
        if not durations:
            continue
        rows.append(
            {
                **split.get((t_kind, source, transport, view_class), {}),
                "kind": t_kind,
                "source": source,
                "transport": transport,
                "view_class": view_class,
                "count": len(durations),
                "min_ms": +round(min(durations), 3),
                "max_ms": +round(max(durations), 3),
                "avg_ms": +round(statistics.fmean(durations), 3),
                "p50_ms": +round(_percentile(durations, 50), 3),
                "p90_ms": +round(_percentile(durations, 90), 3),
                "p99_ms": +round(_percentile(durations, 99), 3),
            }
        )
    rows.sort(key=lambda r: r["p90_ms"], reverse=True)
    return rows


def get_sample_total() -> int:
    """Total samples across all handlers. Diagnostic helper."""
    with _lock:
        return sum(len(v) for v in _samples.values())


def _clear_timings() -> None:
    """Test-only reset."""
    with _lock:
        _samples.clear()
        _turn_samples.clear()
        _turn_phases.clear()
