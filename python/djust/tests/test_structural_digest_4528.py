"""Rust structural change detection without Python tuple trees (#4528).

Verifies ``djust._rust.structural_digest`` across all Python types handled by
``change_detection.deep_fingerprint``, and the row deltas made from its digests:

* sets and frozensets (order-independent canonical hashing)
* ``Decimal``, ``date``, ``datetime`` (naive, UTC, fixed-offset, ZoneInfo, fold),
  ``time``, ``timedelta``, ``UUID``
* scalar subclasses (``SafeString``, ``IntEnum``, custom ``str``/``float``)
* ``STATE_MARKER`` objects with and without ``fingerprint_fields``
* cycles, depth caps, opaque objects (identity serials)
* exact bit-for-bit agreement with ``plain_digest`` on plain data
* ``digest_rows_diff`` classification for ``replace``, ``insert``, and ``remove``
"""

from __future__ import annotations

import datetime as dt
import enum
import random
import uuid
from decimal import Decimal
from typing import Any, List
from zoneinfo import ZoneInfo

import pytest
from django.utils.safestring import mark_safe

from djust import _rust
from djust._internal.state import per_turn as _per_turn
from djust.change_detection import (
    NATIVE_BUDGET,
    content_digest,
    deep_fingerprint,
    native_digest,
    structural_digest,
)


@pytest.fixture(autouse=True)
def _all_on(monkeypatch):
    monkeypatch.setattr(_per_turn, "disabled", frozenset())


class _IntFlag(enum.IntEnum):
    A = 1
    B = 2


class _FloatSub(float):
    pass


class _Opaque:
    def __init__(self, x: int) -> None:
        self.x = x


class _MarkedAll:
    _djust_fingerprint_state = True

    def __init__(self, state: dict) -> None:
        self.state = state


class _MarkedNarrow:
    _djust_fingerprint_state = True
    fingerprint_fields = ("page",)

    def __init__(self, state: dict) -> None:
        self.state = state


def _tree(value: Any) -> Any:
    fp, truncated = deep_fingerprint(value)
    assert not truncated
    return fp


def _sdigest(value: Any) -> bytes:
    out = structural_digest(value)
    assert out is not None, value
    return out[0]


def test_structural_digest_matches_plain_digest_bit_for_bit():
    samples = [
        [{"id": i, "sku": f"SKU-{i}", "price": i * 1.5, "active": i % 2 == 0} for i in range(50)],
        {"nested": (1, True, False, None, -0.0, 0.0, b"xyz", "é😀")},
        [2**100, -(2**100), "\ud800"],
    ]
    for sample in samples:
        p = native_digest(sample, rows=type(sample) is list)
        s = structural_digest(sample, rows=type(sample) is list)
        assert p is not None and s is not None
        assert s[0] == p[0]
        assert s[1] is True
        assert s[2] == p[1]


def test_rich_value_leaves_and_sets_distinguished_accurately():
    unlike = [
        {"v": Decimal("1.5")},
        {"v": Decimal("1.50")},
        {"v": "1.5"},
        {"v": dt.date(2026, 1, 1)},
        {"v": dt.date(2026, 1, 2)},
        {"v": dt.datetime(2026, 1, 1, 12, 0)},
        {"v": dt.datetime(2026, 1, 1, 12, 0, fold=1)},
        {"v": dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)},
        {"v": dt.datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo("America/New_York"))},
        {"v": dt.time(8, 30)},
        {"v": dt.time(8, 30, fold=1)},
        {"v": dt.time(8, 30, tzinfo=dt.timezone.utc)},
        {"v": dt.timedelta(days=1)},
        {"v": dt.timedelta(seconds=86400, microseconds=1)},
        {"v": uuid.UUID(int=42)},
        {"v": uuid.UUID(int=43)},
        {"v": 42},
        {"v": mark_safe("<b>hi</b>")},
        {"v": "<b>hi</b>"},
        {"v": _IntFlag.A},
        {"v": 1},
        {"v": _FloatSub(0.0)},
        {"v": _FloatSub(-0.0)},
        {"v": {1, 2}},
        {"v": {1, 3}},
        {"v": frozenset({1, 4})},
    ]
    digests = []
    for item in unlike:
        out = structural_digest(item)
        assert out is not None
        if (
            item != {"v": "1.5"}
            and item != {"v": 42}
            and item != {"v": "<b>hi</b>"}
            and item != {"v": 1}
        ):
            assert out[1] is False, item
        digests.append(out[0])
    assert len(set(digests)) == len(digests)


def test_sets_are_order_independent_and_match_tree_equality():
    a = {"tags": {"alpha", "beta", "gamma"}}
    b = {"tags": {"gamma", "alpha", "beta"}}
    assert _sdigest(a) == _sdigest(b)
    assert _sdigest(a) != _sdigest({"tags": {"alpha", "beta"}})
    # Nested containers inside frozensets
    fa = frozenset({(1, "a"), (2, "b")})
    fb = frozenset({(2, "b"), (1, "a")})
    assert _sdigest(fa) == _sdigest(fb)


def test_state_marker_respects_fingerprint_fields():
    rows_a = [{"id": 1}]
    rows_b = [{"id": 1}]  # different object identity
    m1 = _MarkedNarrow({"page": 1, "rows": rows_a})
    m2 = _MarkedNarrow({"page": 1, "rows": rows_a})
    assert _sdigest(m1) == _sdigest(m2)
    # Changing an in-place row inside a non-fingerprint_fields key is ignored (compared by leaf identity)
    rows_a[0]["id"] = 999
    assert _sdigest(m1) == _sdigest(m2)
    # Reassigning the rows reference IS detected
    m1.state["rows"] = rows_b
    assert _sdigest(m1) != _sdigest(m2)
    # Whereas _MarkedAll walks every field structurally
    a1 = _MarkedAll({"rows": [{"id": 1}]})
    before = _sdigest(a1)
    a1.state["rows"][0]["id"] = 2
    assert _sdigest(a1) != before


def test_cycles_depth_cap_and_opaque_objects():
    cyc: List[Any] = [1]
    cyc.append(cyc)
    out = structural_digest(cyc)
    assert out is not None and out[1] is False
    # Depth > 32
    deep: Any = []
    for _ in range(35):
        deep = [deep]
    out_deep = structural_digest(deep)
    assert out_deep is not None and out_deep[1] is False
    # Opaque object identity serials
    o1, o2 = _Opaque(1), _Opaque(1)
    assert _sdigest([o1]) == _sdigest([o1])
    assert _sdigest([o1]) != _sdigest([o2])


def test_budget_exhaustion_returns_none_and_truncates_in_content_digest():
    big = [{"x": i, "p": Decimal(i)} for i in range(NATIVE_BUDGET // 4)]
    assert structural_digest(big) is None
    ret, truncated = content_digest(big)
    assert truncated and ret != content_digest(big)[0]


def test_rich_random_equivalence_against_deep_fingerprint():
    rng = random.Random(4528)
    rich_leaves = [
        0,
        1,
        True,
        False,
        0.0,
        -0.0,
        None,
        "a",
        Decimal("1.5"),
        Decimal("1.50"),
        dt.date(2026, 6, 1),
        dt.datetime(2026, 6, 1, 9, 0),
        dt.datetime(2026, 6, 1, 9, 0, tzinfo=dt.timezone.utc),
        dt.time(9, 30),
        dt.timedelta(minutes=5),
        uuid.UUID(int=7),
        mark_safe("<b>x</b>"),
        _IntFlag.A,
    ]

    def make(depth: int = 0) -> Any:
        r = rng.random()
        if depth > 2 or r < 0.5:
            return rng.choice(rich_leaves)
        n = rng.randrange(0, 4)
        if r < 0.7:
            return [make(depth + 1) for _ in range(n)]
        if r < 0.85:
            return {rng.choice(["a", "b", "c", "d"]): make(depth + 1) for _ in range(n)}
        return {rng.choice([1, "a", Decimal("1.5"), dt.date(2026, 1, 1)]) for _ in range(n)}

    seen = {True: 0, False: 0}
    for _ in range(250):
        a = [make(1) for _ in range(rng.randrange(1, 5))]
        b = [make(1) for _ in range(rng.randrange(1, 5))] if rng.random() < 0.5 else list(a)
        eq_tree = _tree(a) == _tree(b)
        eq_rust = _sdigest(a) == _sdigest(b)
        assert eq_rust == eq_tree, (a, b)
        seen[eq_tree] += 1
    assert min(seen.values()) > 20


def test_digest_rows_diff_classifies_replace_insert_remove_and_bulk():
    base = [{"id": i, "qty": i} for i in range(32)]
    _, _, r_base = structural_digest(base, rows=True)
    assert r_base is not None

    # Replace 2 rows
    mod = [dict(r) for r in base]
    mod[3]["qty"] = 999
    mod[28]["qty"] = 888
    _, _, r_mod = structural_digest(mod, rows=True)
    assert _rust.digest_rows_diff(r_base, r_mod) == ("replace", 0, 0, [3, 28])

    # Prepend 1 row
    ins0 = [{"id": 999, "qty": 0}] + base
    _, _, r_ins0 = structural_digest(ins0, rows=True)
    assert _rust.digest_rows_diff(r_base, r_ins0) == ("insert", 0, 1, [])

    # Append 2 rows
    ins_end = base + [{"id": 1000, "qty": 1}, {"id": 1001, "qty": 2}]
    _, _, r_ins_end = structural_digest(ins_end, rows=True)
    assert _rust.digest_rows_diff(r_base, r_ins_end) == ("insert", 32, 2, [])

    # Remove 1 row in middle
    rem = [r for i, r in enumerate(base) if i != 12]
    _, _, r_rem = structural_digest(rem, rows=True)
    assert _rust.digest_rows_diff(r_base, r_rem) == ("remove", 12, 1, [])

    # Both insert and mutate elsewhere -> None (falls back to full sync)
    mixed = [{"id": 999, "qty": 0}] + [dict(r) for r in base]
    mixed[10]["qty"] = -1
    _, _, r_mixed = structural_digest(mixed, rows=True)
    assert _rust.digest_rows_diff(r_base, r_mixed) is None


def test_rust_apply_list_deltas_keeps_loop_cache_clean_slots_warm():
    """Verify Rust apply_list_deltas updates state and preserves untouched LoopItemStore hits."""
    tmpl = (
        '<div dj-root><table>{% for row in items %}<tr id="row-{{ row.id }}">'
        "<td>{{ row.sku }}</td><td>{{ row.qty }}</td></tr>{% endfor %}</table></div>"
    )
    rows = [{"id": i, "sku": f"S-{i}", "qty": i} for i in range(100)]
    rv = _rust.RustLiveView(tmpl, [])
    rv.set_loop_render_cache_enabled(False)  # exercise LoopItemStore directly
    rv.update_state({"items": rows})
    rv.render_with_diff()

    # Patch 1 row -> 99 hits, 1 miss
    rows[50]["qty"] = 999
    assert rv.apply_list_deltas("items", [("replace", 50, rows[50])]) is True
    rv.set_changed_keys(["items"])
    html, patches, _ = rv.render_with_diff()
    assert patches and "999" in html
    assert rv.loop_item_store_hits() == 99
    assert rv.loop_item_store_misses() == 1

    # Prepend 1 row -> ALL 100 existing rows stay warm (100 hits, 1 miss!)
    new_row = {"id": 999, "sku": "S-NEW", "qty": 42}
    rows.insert(0, new_row)
    assert rv.apply_list_deltas("items", [("insert", 0, new_row)]) is True
    rv.set_changed_keys(["items"])
    html, patches, _ = rv.render_with_diff()
    assert patches and "S-NEW" in html
    assert rv.loop_item_store_hits() == 100
    assert rv.loop_item_store_misses() == 1

    # Remove 1 row -> ALL 100 surviving rows stay warm (100 hits, 0 misses!)
    rows.pop(10)
    assert rv.apply_list_deltas("items", [("remove", 10)]) is True
    rv.set_changed_keys(["items"])
    html, patches, _ = rv.render_with_diff()
    assert patches and 'id="row-9"' not in html
    assert rv.loop_item_store_hits() == 100
    assert rv.loop_item_store_misses() == 0
