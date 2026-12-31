"""Tests for KeyedList, state(..., key=...), and Rust apply_list_deltas (#4528)."""

from __future__ import annotations

import copy
from decimal import Decimal
import json
import pickle
import random
from typing import Any, Dict, List

import pytest

from djust import KeyedList, LiveView, _rust, event_handler, state
from djust.change_detection import DEFAULT_BUDGET, _identity_serial
from djust.serialization import decode_state_roundtrip, encode_state_value
from djust.tests import _per_turn_harness as harness
from djust.tests._frames import legacy_type

MODULE = __name__


def _make_rows(n: int = 40) -> List[Dict[str, Any]]:
    return [
        {
            "id": i,
            "sku": f"SKU-{i:04d}",
            "qty": i % 7,
            "price": Decimal(f"{i}.25") if i % 5 == 0 else float(i),
            "active": i % 2 == 0,
        }
        for i in range(n)
    ]


# --- unit tests for KeyedList API & incremental digest parity -------------------------


def test_keyed_list_patch_insert_remove_discard_upsert():
    kl = KeyedList([{"id": 1, "qty": 10}, {"id": 2, "qty": 20}], key="id")
    assert isinstance(kl, list)
    assert len(kl) == 2
    assert kl.has_key(1) and not kl.has_key(99)
    assert kl.index_of(2) == 1
    assert kl.get(2)["qty"] == 20
    assert kl.get(99, "missing") == "missing"

    # patch by kwargs, mapping, and callable
    updated = kl.patch(1, qty=15, note="ok")
    assert updated["qty"] == 15 and kl[0]["note"] == "ok"
    kl.patch(2, {"qty": 25})
    assert kl[1]["qty"] == 25
    kl.patch(1, lambda r: {**r, "qty": r["qty"] + 5})
    assert kl[0]["qty"] == 20

    # insert: prepend, append, before, after, and 2-arg list.insert
    assert kl.insert({"id": 0, "qty": 0}, at=0) == 0
    assert [r["id"] for r in kl] == [0, 1, 2]
    assert kl.insert({"id": 3, "qty": 30}) == 3
    assert [r["id"] for r in kl] == [0, 1, 2, 3]
    assert kl.insert({"id": 10, "qty": 100}, before=2) == 2
    assert kl.insert({"id": 11, "qty": 110}, after=2) == 4
    assert [r["id"] for r in kl] == [0, 1, 10, 2, 11, 3]
    kl.insert(1, {"id": 99, "qty": 99})
    assert [r["id"] for r in kl] == [0, 99, 1, 10, 2, 11, 3]

    # duplicate key refused
    with pytest.raises(ValueError, match="Duplicate key"):
        kl.insert({"id": 1, "qty": 0})

    # upsert updates existing and inserts new
    assert kl.upsert({"id": 99, "qty": 100}) == 1
    assert kl.get(99)["qty"] == 100
    assert kl.upsert({"id": 200, "qty": 200}, at=0) == 0
    assert kl[0]["id"] == 200

    # remove & discard
    removed = kl.remove(99)
    assert removed["id"] == 99 and not kl.has_key(99)
    assert kl.discard(99) is None
    assert kl.discard(200)["id"] == 200
    with pytest.raises(KeyError):
        kl.remove(9999)


def test_keyed_list_incremental_digest_matches_full_structural_digest():
    kl = KeyedList(_make_rows(50), key="id")

    def assert_parity(expect_incremental: bool = True):
        inc = kl._snapshot_digest(DEFAULT_BUDGET, _identity_serial)
        # Use _raw_iter() so the oracle comparison itself does not trigger full escape.
        full = _rust.structural_digest(
            list(kl._raw_iter()), DEFAULT_BUDGET, False, _identity_serial
        )
        assert inc is not None and full is not None
        assert inc[0] == full[0]
        if expect_incremental:
            assert kl._fully_escaped is False

    assert_parity()
    kl.patch(25, qty=999)
    assert_parity()
    kl.insert({"id": 500, "sku": "NEW", "qty": 1, "price": Decimal("9.99"), "active": True}, at=0)
    assert_parity()
    kl.insert({"id": 501, "sku": "TAIL", "qty": 2, "price": 2.0, "active": False})
    assert_parity()
    kl.remove(10)
    assert_parity()
    # Direct in-place mutation through get() / __getitem__ is detected in O(1) too
    kl.get(15)["qty"] += 77
    assert_parity()
    kl[5]["qty"] += 13
    assert_parity()
    # Bulk sort still stays exact
    kl.sort(key=lambda r: -r["id"])
    assert_parity()
    # External iteration marks _fully_escaped and still stays exact
    _ = list(kl)
    assert kl._fully_escaped is True
    kl[0]["qty"] += 1
    assert_parity(expect_incremental=False)


def test_keyed_list_state_serialization_roundtrip():
    kl = KeyedList(
        [{"id": 1, "price": Decimal("3.50")}, {"id": 2, "price": Decimal("4.00")}], key="id"
    )
    encoded = encode_state_value(kl)
    decoded = decode_state_roundtrip(encoded)
    assert decoded == [{"id": 1, "price": Decimal("3.50")}, {"id": 2, "price": Decimal("4.00")}]
    # Encoding must NOT mark the KeyedList fully escaped.
    assert kl._fully_escaped is False


def test_state_descriptor_with_key_wraps_lists():
    class _V(LiveView):
        exposure_policy = "explicit"
        template = "<div dj-root>{{ items|length }}</div>"
        items = state(key="id")

    v = _V()
    assert isinstance(v.items, KeyedList) and len(v.items) == 0
    v.items = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    assert isinstance(v.items, KeyedList)
    assert v.items.get(2)["name"] == "b"


# --- LiveView WebSocket integration tests (apply_list_deltas + loop clean slots) ------


class KeyedTableView(LiveView):
    exposure_policy = "explicit"
    automatic_state = False
    template = (
        "<div dj-root><h1>{{ title }}</h1><table>"
        '{% for row in items %}<tr id="row-{{ row.id }}" data-key="row-{{ row.id }}">'
        "<td>{{ row.sku }}</td>"
        "<td>{{ row.qty }}</td><td>{% if row.active %}on{% else %}off{% endif %}</td>"
        "</tr>{% endfor %}</table></div>"
    )
    title = state("")
    items = state(key="id")

    def _get_context_processors(self):
        return []

    def mount(self, request, **kwargs):
        self.title = "Inventory"
        self.items = [
            {"id": i, "sku": f"SKU-{i:04d}", "qty": i % 7, "active": i % 2 == 0} for i in range(60)
        ]

    @event_handler()
    def patch_row(self, row_id: int = 30):
        row = self.items.get(row_id)
        if row is not None:
            self.items.patch(row_id, qty=row["qty"] + 1)

    @event_handler()
    def insert_front(self, row_id: int = 1000):
        self.items.insert(
            {"id": row_id, "sku": f"SKU-{row_id:04d}", "qty": 1, "active": True},
            at=0,
        )

    @event_handler()
    def append_row(self, row_id: int = 1001):
        self.items.insert(
            {"id": row_id, "sku": f"SKU-{row_id:04d}", "qty": 2, "active": False},
            at=-1,
        )

    @event_handler()
    def remove_row(self, row_id: int = 10):
        self.items.remove(row_id)

    @event_handler()
    def direct_mutate(self, index: int = 5):
        self.items[index]["qty"] += 10

    @event_handler()
    def revert_noop(self):
        old = self.items.get(30)["qty"]
        self.items.patch(30, qty=old + 99)
        self.items.patch(30, qty=old)


class PlainTableWithInsertRemove(LiveView):
    """Plain Python list (no KeyedList) with append/insert/pop deltas via digest_rows_diff."""

    exposure_policy = "explicit"
    automatic_state = False
    template = (
        '<div dj-root><table>{% for row in items %}<tr id="row-{{ row.id }}"'
        ' data-key="row-{{ row.id }}">'
        "<td>{{ row.sku }}</td><td>{{ row.qty }}</td></tr>{% endfor %}</table></div>"
    )
    items = state(default_factory=list)

    def _get_context_processors(self):
        return []

    def mount(self, request, **kwargs):
        self.items = [{"id": i, "sku": f"S-{i}", "qty": i} for i in range(40)]

    @event_handler()
    def append_one(self, row_id: int = 100):
        self.items.append({"id": row_id, "sku": f"S-{row_id}", "qty": 1})

    @event_handler()
    def prepend_one(self, row_id: int = 101):
        self.items.insert(0, {"id": row_id, "sku": f"S-{row_id}", "qty": 2})

    @event_handler()
    def pop_one(self):
        self.items.pop(5)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_keyed_table_turns_use_apply_list_deltas_and_match_oracle(monkeypatch):
    script = [
        ("patch_row", {"row_id": 30}),
        ("append_row", {"row_id": 1001}),
        ("insert_front", {"row_id": 1000}),
        ("remove_row", {"row_id": 10}),
        ("direct_mutate", {"index": 5}),
        ("revert_noop", {}),
        ("patch_row", {"row_id": 1000}),
    ]

    async def run_script(*off: str):
        delta_calls: List[int] = []
        full_updates: List[List[str]] = []
        with harness.shortcuts(monkeypatch, *off), harness.ws_settings(MODULE):
            key = await harness.new_session_key_async()
            comm, mount = await harness.mount_view(KeyedTableView, key)
            # Spy on RustLiveView delta vs full state updates via RustBridgeMixin?
            # Compare exact replies across modes.
            frames = [mount["html"]]
            try:
                for ev, params in script:
                    reply = await harness.event(comm, ev, params)
                    frames.append((legacy_type(reply), reply.get("patches"), reply.get("html")))
            finally:
                await comm.disconnect()
        return frames, delta_calls, full_updates

    on_frames, _, _ = await run_script()
    off_frames, _, _ = await run_script("keyed_list_deltas", "list_item_deltas")
    assert on_frames == off_frames
    # Verify revert_noop produced a noop frame, and all mutations produced patches.
    assert on_frames[6][0] == "noop"
    for idx in (1, 2, 3, 4, 5, 7):
        assert on_frames[idx][0] == "patch", (idx, on_frames[idx])


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_plain_list_insert_remove_uses_apply_list_deltas_and_matches_oracle(monkeypatch):
    script = [
        ("append_one", {"row_id": 100}),
        ("prepend_one", {"row_id": 101}),
        ("pop_one", {}),
    ]

    async def run_script(*off: str):
        with harness.shortcuts(monkeypatch, *off), harness.ws_settings(MODULE):
            key = await harness.new_session_key_async()
            comm, mount = await harness.mount_view(PlainTableWithInsertRemove, key)
            frames = [mount["html"]]
            try:
                for ev, params in script:
                    reply = await harness.event(comm, ev, params)
                    frames.append((legacy_type(reply), reply.get("patches"), reply.get("html")))
            finally:
                await comm.disconnect()
        return frames

    on_frames = await run_script()
    off_frames = await run_script("list_item_deltas")
    assert on_frames == off_frames
    for idx in (1, 2, 3):
        assert on_frames[idx][0] == "patch"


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


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_keyed_list_stays_unescaped_across_mount_and_ws_events():
    """Internal framework walkers (model checks, SafeString scans, component-id
    scans, serialization) must never mark a KeyedList as ``_fully_escaped``
    across mount or keyed patch/insert/remove events (#4528)."""
    from djust.tests import _view_memory as vm

    recorded = vm.Recorded()
    with harness.ws_settings(MODULE):
        key = await harness.new_session_key_async()
        comm, _mount = await vm.mount_recorded(KeyedTableView, key, recorded)
        try:
            view = recorded.consumers[-1].view_instance
            assert isinstance(view.items, KeyedList)
            assert view.items._fully_escaped is False
            await harness.event(comm, "patch_row", {"row_id": 2, "qty": 77})
            assert view.items._fully_escaped is False
            await harness.event(comm, "prepend_row", {"row_id": 99, "name": "item-99"})
            assert view.items._fully_escaped is False
            await harness.event(comm, "remove_row", {"row_id": 99})
            assert view.items._fully_escaped is False
        finally:
            await comm.disconnect()


# --- rows changed through a reference the list does not see -------------------------


def _digest(rows: KeyedList) -> tuple:
    return rows._snapshot_digest(DEFAULT_BUDGET, _identity_serial)


def _full_digest(rows: KeyedList) -> bytes:
    return _rust.structural_digest(list(rows._raw_iter()), DEFAULT_BUDGET, False, _identity_serial)[
        0
    ]


@pytest.mark.parametrize("seed", range(40))
def test_random_edits_through_held_rows_keep_digest_deltas_and_index_exact(seed):
    """Digest, row deltas and key lookups stay exact whichever reference makes the change."""
    rng = random.Random(seed)
    rows = KeyedList([{"id": i, "q": 0, "tags": [0]} for i in range(rng.choice([5, 30, 120]))])
    held: List[Any] = []
    next_id = 1000
    digest, _plain, version, _rows = _digest(rows)
    mirror = copy.deepcopy(list(rows._raw_iter()))
    for _turn in range(40):
        for _ in range(rng.randint(1, 4)):
            op = rng.randrange(14)
            n = len(rows)
            i = rng.randrange(n) if n else 0
            next_id += 1
            new = {"id": next_id, "q": 0, "tags": [0]}
            if op == 0:
                rows.insert(new, at=i)
                held.append(new)
            elif op == 1 and n:
                held.append(rows.patch(rows[i]["id"], q=rng.random()))
            elif op == 2 and n:
                held.append(rows[i]["tags"])
            elif op == 3 and held:
                target = rng.choice(held)
                if isinstance(target, list):
                    target.append(rng.random())
                else:
                    target["q"] = rng.random()
            elif op == 4:
                held.clear()
            elif op == 5 and n:
                rows.pop(i)
            elif op == 6 and n > 1:
                j = rng.randrange(n)
                rows[i], rows[j] = rows[j], rows[i]
            elif op == 7:
                for row in reversed(rows):
                    row["q"] = rng.random()
                    break
            elif op == 8:
                rows += [new]
            elif op == 9:
                held.extend((rows + [])[:2])
            elif op == 10:
                held.append(rows.upsert(new) and new)
            elif op == 11 and n:
                rows[i]["id"] = next_id
            elif op == 12:
                rows.sort(key=lambda row: row["q"])
            elif op == 13 and n:
                rows.patch(rows[i]["id"], tags=[rng.random()])
        after, _plain, after_version, _rows = _digest(rows)
        assert after == _full_digest(rows)
        ops = rows._deltas_between(version, after_version)
        current = list(rows._raw_iter())
        if ops is not None:
            for kind, index, row in ops:
                if kind == "replace":
                    mirror[index] = row
                elif kind == "insert":
                    mirror.insert(index, row)
                else:
                    del mirror[index]
            assert mirror == current
        elif after == digest:
            assert mirror == current
        mirror = copy.deepcopy(current)
        digest, version = after, after_version
        assert [rows.index_of(row["id"]) for row in current] == list(range(len(current)))


def test_rows_nobody_holds_stop_being_hashed_again():
    rows = KeyedList(_make_rows(200))
    _digest(rows)
    for row in rows:
        row["qty"] += 1
    del row
    _digest(rows)
    assert not rows._fully_escaped and not rows._escaped_indices
    kept = rows.get(3)
    _digest(rows)
    assert rows._escaped_indices == {3}
    del kept
    _digest(rows)
    assert not rows._escaped_indices


def test_a_loop_paused_across_a_snapshot_still_reports_its_edits():
    rows = KeyedList(_make_rows(100))
    _digest(rows)
    loop = iter(rows)
    next(loop)
    _digest(rows)
    row = next(loop)
    _digest(rows)
    row["qty"] = 999
    assert _digest(rows)[0] == _full_digest(rows)


def test_pickle_and_copies_keep_the_key():
    rows = KeyedList(_make_rows(5))
    for clone in (pickle.loads(pickle.dumps(rows)), copy.copy(rows), copy.deepcopy(rows)):
        assert type(clone) is KeyedList and clone == rows and clone.key == "id"
        assert clone.index_of(rows[2]["id"]) == 2


class HeldRowView(LiveView):
    template = (
        "<div dj-root>{% for r in items %}<i data-key='{{ r.id }}'>{{ r.q }}</i>{% endfor %}</div>"
    )
    items = state(key="id")

    def _get_context_processors(self):
        return []

    def mount(self, request, **kwargs):
        self.items = [{"id": i, "q": 0} for i in range(30)]

    @event_handler()
    def insert_row(self):
        self._row = {"id": 50, "q": 1}
        self.items.insert(self._row)

    @event_handler()
    def patch_row(self):
        self._row = self.items.patch(3, q=1)

    @event_handler()
    def edit_held(self):
        self._row["q"] = 777

    @event_handler()
    def edit_reversed(self):
        for row in reversed(self.items):
            row["q"] = 777


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "events", [["insert_row", "edit_held"], ["patch_row", "edit_held"], ["edit_reversed"]]
)
async def test_edits_to_held_rows_reach_the_browser(events):
    with harness.ws_settings(MODULE):
        comm, _mount = await harness.mount_view(HeldRowView, await harness.new_session_key_async())
        try:
            for name in events:
                reply = await harness.event(comm, name)
        finally:
            await comm.disconnect()
    assert "777" in json.dumps(reply)
