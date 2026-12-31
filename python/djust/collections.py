"""Keyed collection helpers for O(changed) change detection and Rust row deltas (#4528).

:class:`KeyedList` is a drop-in ``list`` subclass indexed by a row key (default
``"id"``). Mutating a 1,000-row table through :meth:`~KeyedList.patch`,
:meth:`~KeyedList.insert`, or :meth:`~KeyedList.remove` maintains:

1. an incremental per-row 16-byte Rust digest buffer so change detection
   re-hashes only the touched row(s) (~5 µs instead of walking all 1,000 rows),
   while producing a root digest **bit-for-bit identical** to a full
   ``djust._rust.structural_digest`` walk; and
2. an ordered delta log of ``("replace" | "insert" | "remove", index, row)``
   operations so ``_sync_state_to_rust`` ships only the changed row(s) to
   ``RustLiveView.apply_list_deltas`` — keeping Rust's ``LoopItemStore`` and
   ``LoopRenderCache`` clean slots warm across updates, inserts, and removals.

Declare a keyed state field directly with ``state(key="id")`` or construct
``KeyedList(rows, key="id")`` directly::

    class InventoryView(LiveView):
        items = state(key="id")

        def mount(self, request, **kwargs):
            self.items = load_rows()

        @event_handler()
        def bump(self, row_id: int):
            row = self.items.get(row_id)
            if row is not None:
                self.items.patch(row_id, qty=row["qty"] + 1)

        @event_handler()
        def add_row(self, row: dict):
            self.items.insert(row, at=0)

        @event_handler()
        def delete_row(self, row_id: int):
            self.items.remove(row_id)

Changing a row in place works as it does for a plain list. A row that something
besides the list still refers to (``get()``, indexing, iteration, the row passed to
``insert()``, the one ``patch()`` returns) is hashed again on every snapshot until
that reference is gone, and with more than 64 such rows the whole list is.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
import datetime
import decimal
import functools
from sys import getrefcount
import threading
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import uuid

from django.utils.safestring import SafeString

from . import _per_turn

__all__ = ["KeyedList"]

_MISSING: Any = object()
_MAX_ESCAPED = 64
_MAX_TURN_LOG = 512

#: Values nothing can change in place.
_ATOMS = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        complex,
        str,
        bytes,
        SafeString,
        decimal.Decimal,
        datetime.date,
        datetime.datetime,
        datetime.time,
        datetime.timedelta,
        uuid.UUID,
    }
)
_MAX_PRIVATE_DEPTH = 8

KeySpec = Union[str, Callable[[Any], Hashable]]


_probe: List[Any] = [{}]
#: What ``getrefcount(container[index])`` reports when only the container holds the item.
_ONE_HOLDER = getrefcount(_probe[0])


def _items_private(value: Any, depth: int) -> bool:
    """Whether nothing outside *value* refers to a mutable object inside it."""
    kind = type(value)
    if kind is dict:
        keys: Any = value
    elif kind is list or kind is tuple:
        keys = range(len(value))
    else:
        return False  # an object: anything may refer to its attributes
    for key in keys:
        if type(value[key]) in _ATOMS:
            continue
        if depth >= _MAX_PRIVATE_DEPTH or getrefcount(value[key]) > _ONE_HOLDER:
            return False
        if not _items_private(value[key], depth + 1):
            return False
    return True


def _locked(method: Any) -> Any:
    """Run *method* under the list's lock: a background task may change it during a snapshot."""

    @functools.wraps(method)
    def inner(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return inner


def _restore(rows: List[Any], key: Any) -> "KeyedList":
    return KeyedList(rows, key=key)


def _make_key_fn(key: KeySpec) -> Callable[[Any], Hashable]:
    if callable(key):
        return key
    if not isinstance(key, str) or not key:
        raise TypeError("KeyedList key must be a non-empty attribute/key name or callable")
    attr = key

    def _extract(item: Any) -> Hashable:
        if isinstance(item, Mapping):
            return item[attr]  # type: ignore[no-any-return]
        return getattr(item, attr)  # type: ignore[no-any-return]

    return _extract


class KeyedList(list):  # type: ignore[type-arg]
    """Drop-in ``list`` subclass with O(1) keyed ``patch``, ``insert``, and ``remove``.

    Every instance behaves as a standard Python ``list`` in templates, JSON
    serialization, and automatic server state, while tracking exact row deltas
    and maintaining an incremental Rust digest buffer so 1-row updates bypass
    full-list walks and full-list Rust state rebuilds.
    """

    __slots__ = (
        "_key_spec",
        "_key_fn",
        "_index_by_key",
        "_index_dirty",
        "_version",
        "_row_digests",
        "_row_plain",
        "_row_nodes",
        "_total_nodes",
        "_root_digest",
        "_digest_version",
        "_digest_budget",
        "_escaped_indices",
        "_fully_escaped",
        "_pending_ops",
        "_ops_overflow",
        "_delta_log",
        "_delta_base_version",
        "_log_overflow_version",
        "_lock",
    )

    def __init__(self, items: Iterable[Any] = (), *, key: KeySpec = "id") -> None:
        super().__init__(items)
        self._lock = threading.RLock()
        self._key_spec: KeySpec = key
        self._key_fn: Callable[[Any], Hashable] = _make_key_fn(key)
        self._index_by_key: Dict[Hashable, int] = {}
        self._index_dirty: bool = True
        self._version: int = 0
        self._row_digests: Optional[bytearray] = None
        self._row_plain: Optional[bytearray] = None
        self._row_nodes: Optional[List[int]] = None
        self._total_nodes: int = 0
        self._root_digest: Optional[bytes] = None
        self._digest_version: int = -1
        self._digest_budget: int = 0
        self._escaped_indices: Set[int] = set()
        self._fully_escaped: bool = False
        self._pending_ops: List[Tuple[str, int, Any]] = []
        self._ops_overflow: bool = False
        # Ordered history of `(resulting_version, kind, index, row)` for cross-snapshot
        # delta extraction without copying the whole row buffer per turn.
        self._delta_log: List[Tuple[int, str, int, Any]] = []
        self._delta_base_version: int = 0
        self._log_overflow_version: int = -1

    @property
    def key(self) -> KeySpec:
        """The key attribute name or extractor callable."""
        return self._key_spec

    # ------------------------------------------------------------------
    # Key index helpers
    # ------------------------------------------------------------------

    def _ensure_index(self) -> Dict[Hashable, int]:
        if self._index_dirty:
            extract = self._key_fn
            idx_map: Dict[Hashable, int] = {}
            for i, item in enumerate(list.__iter__(self)):
                idx_map[extract(item)] = i
            self._index_by_key = idx_map
            self._index_dirty = False
        return self._index_by_key

    def _find(self, key_value: Hashable) -> Optional[int]:
        """Index of the row whose key is *key_value*, or ``None``.

        A row's key can change in place, so a hit is checked, and a miss is looked up
        again when rows were handed out.
        """
        idx = self._ensure_index().get(key_value)
        if idx is not None and self._key_fn(list.__getitem__(self, idx)) == key_value:
            return idx
        if idx is None and not self._fully_escaped and not self._escaped_indices:
            return None
        self._index_dirty = True
        return self._ensure_index().get(key_value)

    def _mark_escaped(self, index: int) -> None:
        if self._fully_escaped:
            return
        self._escaped_indices.add(index)
        if len(self._escaped_indices) > _MAX_ESCAPED:
            self._fully_escaped = True
            self._escaped_indices.clear()

    def _shift_escaped_on_insert(self, index: int) -> None:
        if self._escaped_indices:
            self._escaped_indices = {i + 1 if i >= index else i for i in self._escaped_indices}

    def _shift_escaped_on_remove(self, index: int) -> None:
        if self._escaped_indices:
            shifted: Set[int] = set()
            for i in self._escaped_indices:
                if i < index:
                    shifted.add(i)
                elif i > index:
                    shifted.add(i - 1)
            self._escaped_indices = shifted

    def _record_op(self, kind: str, index: int, row: Any) -> None:
        self._version += 1
        if not self._ops_overflow:
            limit = max(16, list.__len__(self) // 4)
            if len(self._pending_ops) >= limit:
                self._ops_overflow = True
                self._pending_ops.clear()
            else:
                self._pending_ops.append((kind, index, row))
        if len(self._delta_log) >= _MAX_TURN_LOG:
            self._delta_log.clear()
            self._delta_base_version = self._version
            self._log_overflow_version = self._version
        else:
            self._delta_log.append((self._version, kind, index, row))

    def _invalidate_bulk(self) -> None:
        self._version += 1
        self._index_dirty = True
        self._ops_overflow = True
        self._pending_ops.clear()
        self._delta_log.clear()
        self._delta_base_version = self._version
        self._log_overflow_version = self._version
        self._row_digests = None
        self._row_plain = None
        self._row_nodes = None
        self._root_digest = None
        self._digest_version = -1

    # ------------------------------------------------------------------
    # Ergonomic keyed API: get, has_key, index_of, patch, insert, remove, discard, upsert
    # ------------------------------------------------------------------

    @_locked
    def has_key(self, key_value: Hashable) -> bool:
        """Return ``True`` if a row with *key_value* is present (O(1))."""
        return self._find(key_value) is not None

    @_locked
    def index_of(self, key_value: Hashable) -> int:
        """Return the integer index of the row with *key_value* (O(1)), or raise ``KeyError``."""
        idx = self._find(key_value)
        if idx is None:
            raise KeyError(key_value)
        return idx

    @_locked
    def get(self, key_value: Hashable, default: Any = None) -> Any:
        """Return the row with *key_value*, or *default* if absent (O(1))."""
        idx = self._find(key_value)
        if idx is None:
            return default
        row = list.__getitem__(self, idx)
        self._mark_escaped(idx)
        return row

    @_locked
    def patch(
        self,
        key_value: Hashable,
        updates: Any = None,
        /,
        **fields: Any,
    ) -> Any:
        """Update one row in place by key and record an O(1) replace delta.

        Accepts any combination of:
        * keyword field updates: ``items.patch(42, qty=10, active=True)``
        * a mapping of fields: ``items.patch(42, {"qty": 10})``
        * a transform callable: ``items.patch(42, lambda row: {**row, "qty": row["qty"] + 1})``

        Raises ``KeyError`` if *key_value* is not present, or ``ValueError`` if
        the update changes the row's key to a key already held by another row.
        Returns the updated row.
        """
        idx = self.index_of(key_value)
        old_row = list.__getitem__(self, idx)

        if callable(updates):
            if fields:
                raise TypeError("patch() cannot combine a callable updater with keyword fields")
            new_row = updates(old_row)
        else:
            merged: Dict[str, Any] = {}
            if updates is not None:
                if not isinstance(updates, Mapping):
                    raise TypeError("patch() updates must be a mapping or callable")
                merged.update(updates)
            if fields:
                merged.update(fields)
            if isinstance(old_row, dict):
                # Shallow copy isolates the stored dict from any prior `get()` reference.
                new_row = dict(old_row)
                new_row.update(merged)
            else:
                new_row = old_row
                for attr_name, attr_val in merged.items():
                    setattr(new_row, attr_name, attr_val)

        new_key = self._key_fn(new_row)
        if new_key != key_value:
            if self._find(new_key) not in (None, idx):
                raise ValueError(f"Duplicate key in KeyedList: {new_key!r}")
            idx_map = self._ensure_index()
            idx_map.pop(key_value, None)
            idx_map[new_key] = idx

        list.__setitem__(self, idx, new_row)
        self._mark_escaped(idx)
        self._record_op("replace", idx, new_row)
        return new_row

    @_locked
    def insert(  # type: ignore[override]
        self,
        item_or_index: Any,
        item: Any = _MISSING,
        *,
        at: int = -1,
        before: Any = _MISSING,
        after: Any = _MISSING,
    ) -> int:
        """Insert a row and record an O(1) insert delta.

        Supports both keyed insertion and standard ``list.insert(index, item)``:

        * ``items.insert(row)`` — appends at the end (``at=-1``)
        * ``items.insert(row, at=0)`` — prepends at index 0
        * ``items.insert(row, before=existing_key)`` — inserts immediately before *existing_key*
        * ``items.insert(row, after=existing_key)`` — inserts immediately after *existing_key*
        * ``items.insert(index, row)`` — positional ``list.insert`` compatibility

        Raises ``ValueError`` if a row with the same key already exists.
        Returns the integer index where the row was inserted.
        """
        if item is not _MISSING:
            # Standard list.insert(index, row) two-arg signature.
            if not isinstance(item_or_index, int):
                raise TypeError("list index must be an integer")
            row = item
            n = list.__len__(self)
            idx = item_or_index
            if idx < 0:
                idx = max(0, n + idx)
            elif idx > n:
                idx = n
        else:
            row = item_or_index
            if before is not _MISSING and after is not _MISSING:
                raise ValueError("insert() accepts at most one of 'before' and 'after'")
            n = list.__len__(self)
            if before is not _MISSING:
                idx = self.index_of(before)
            elif after is not _MISSING:
                idx = self.index_of(after) + 1
            elif at == -1 or at >= n:
                idx = n
            elif at < 0:
                idx = max(0, n + at + 1)
            else:
                idx = at

        row_key = self._key_fn(row)
        if self._find(row_key) is not None:
            raise ValueError(f"Duplicate key in KeyedList: {row_key!r}")

        n = list.__len__(self)
        if idx == n:
            list.append(self, row)
            self._index_by_key[row_key] = idx
        else:
            list.insert(self, idx, row)
            self._index_dirty = True
            self._shift_escaped_on_insert(idx)

        self._mark_escaped(idx)
        self._record_op("insert", idx, row)
        return idx

    @_locked
    def remove(self, key_or_item: Any) -> Any:  # type: ignore[override]
        """Remove and return the row with *key_or_item* (O(1) by key).

        If *key_or_item* is not directly a stored key, also checks whether it is
        a row object whose extracted key matches an entry equal to it (preserving
        ``list.remove(item)`` ergonomics). Raises ``KeyError`` if not found.
        """
        idx: Optional[int] = None
        removed_key: Hashable = None
        try:
            idx = self._find(key_or_item)
            removed_key = key_or_item
        except TypeError:
            # Unhashable argument (e.g. a dict row passed directly): extract its key.
            pass
        if idx is None:
            try:
                candidate_key = self._key_fn(key_or_item)
                candidate_idx = self._find(candidate_key)
                if (
                    candidate_idx is not None
                    and list.__getitem__(self, candidate_idx) == key_or_item
                ):
                    idx = candidate_idx
                    removed_key = candidate_key
            except (KeyError, AttributeError, TypeError):
                pass
        if idx is None:
            raise KeyError(key_or_item)

        last_idx = list.__len__(self) - 1
        removed = list.pop(self, idx)
        if idx == last_idx:
            self._index_by_key.pop(removed_key, None)
        else:
            self._index_dirty = True
        self._shift_escaped_on_remove(idx)
        self._record_op("remove", idx, None)
        return removed

    @_locked
    def discard(self, key_value: Hashable) -> Any:
        """Remove and return the row with *key_value*, or ``None`` if absent."""
        if self._find(key_value) is None:
            return None
        return self.remove(key_value)

    @_locked
    def upsert(self, item: Any, *, at: int = -1) -> int:
        """Replace an existing row with the same key, or insert *item* at *at*."""
        row_key = self._key_fn(item)
        idx = self._find(row_key)
        if idx is not None:
            list.__setitem__(self, idx, item)
            self._mark_escaped(idx)
            self._record_op("replace", idx, item)
            return idx
        return self.insert(item, at=at)

    # ------------------------------------------------------------------
    # Standard list protocol overrides (maintain index & delta soundness)
    # ------------------------------------------------------------------

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, int):
            n = list.__len__(self)
            norm = index + n if index < 0 else index
            row = list.__getitem__(self, index)
            if 0 <= norm < n:
                self._mark_escaped(norm)
            return row
        part = list.__getitem__(self, index)
        self._fully_escaped = True
        return part

    # The mark is made per row, with the row already held: a background task may loop
    # over the list while another event takes a snapshot.
    def __iter__(self) -> Iterator[Any]:
        for row in list.__iter__(self):
            self._fully_escaped = True
            yield row

    def __reversed__(self) -> Iterator[Any]:
        for row in list.__reversed__(self):
            self._fully_escaped = True
            yield row

    def __add__(self, other: Any) -> Any:
        out = list.__add__(self, other)
        self._fully_escaped = True
        return out

    def __radd__(self, other: Any) -> Any:
        out = other + list(list.__iter__(self))
        self._fully_escaped = True
        return out

    def __mul__(self, count: Any) -> Any:
        out = list.__mul__(self, count)
        self._fully_escaped = True
        return out

    __rmul__ = __mul__

    def __iadd__(self, items: Iterable[Any]) -> "KeyedList":  # type: ignore[override,misc]
        self.extend(items)
        return self

    @_locked
    def __imul__(self, count: Any) -> "KeyedList":
        list.__imul__(self, count)
        self._invalidate_bulk()
        return self

    def __reduce__(self) -> Any:
        rows = list(list.__iter__(self))
        self._fully_escaped = True
        return _restore, (rows, self._key_spec)

    def __reduce_ex__(self, protocol: Any) -> Any:
        return self.__reduce__()

    def _raw_iter(self) -> Any:
        """Framework-internal read-only iterator that does not mark rows escaped."""
        return list.__iter__(self)

    @_locked
    def __setitem__(self, index: Any, value: Any) -> None:
        if isinstance(index, int):
            n = list.__len__(self)
            norm = index + n if index < 0 else index
            if 0 <= norm < n:
                old_key = self._key_fn(list.__getitem__(self, norm))
                new_key = self._key_fn(value)
                list.__setitem__(self, norm, value)
                if old_key != new_key:
                    self._index_dirty = True
                self._mark_escaped(norm)
                self._record_op("replace", norm, value)
                return
        list.__setitem__(self, index, value)
        self._invalidate_bulk()

    @_locked
    def __delitem__(self, index: Any) -> None:
        if isinstance(index, int):
            n = list.__len__(self)
            norm = index + n if index < 0 else index
            if 0 <= norm < n:
                old_key = self._key_fn(list.__getitem__(self, norm))
                list.__delitem__(self, norm)
                if norm == n - 1 and not self._index_dirty:
                    self._index_by_key.pop(old_key, None)
                else:
                    self._index_dirty = True
                self._shift_escaped_on_remove(norm)
                self._record_op("remove", norm, None)
                return
        list.__delitem__(self, index)
        self._invalidate_bulk()

    def append(self, item: Any) -> None:
        self.insert(item, at=-1)

    @_locked
    def pop(self, index: int = -1) -> Any:  # type: ignore[override]
        n = list.__len__(self)
        if n == 0:
            return list.pop(self, index)
        norm = index + n if index < 0 else index
        if not (0 <= norm < n):
            return list.pop(self, index)
        old_key = self._key_fn(list.__getitem__(self, norm))
        removed = list.pop(self, norm)
        if norm == n - 1 and not self._index_dirty:
            self._index_by_key.pop(old_key, None)
        else:
            self._index_dirty = True
        self._shift_escaped_on_remove(norm)
        self._record_op("remove", norm, None)
        return removed

    @_locked
    def extend(self, items: Iterable[Any]) -> None:
        list.extend(self, items)
        self._invalidate_bulk()

    @_locked
    def clear(self) -> None:
        list.clear(self)
        self._index_by_key.clear()
        self._index_dirty = False
        self._escaped_indices.clear()
        self._fully_escaped = False
        self._invalidate_bulk()

    @_locked
    def sort(self, *args: Any, **kwargs: Any) -> None:
        list.sort(self, *args, **kwargs)
        self._invalidate_bulk()

    @_locked
    def reverse(self) -> None:
        list.reverse(self)
        self._invalidate_bulk()

    def copy(self) -> "KeyedList":
        out = KeyedList(list.__iter__(self), key=self._key_spec)
        self._fully_escaped = True
        return out

    # ------------------------------------------------------------------
    # Incremental Rust digest & delta extraction (used by change_detection / rust_bridge)
    # ------------------------------------------------------------------

    @_locked
    def _snapshot_digest(
        self, budget: int, identity_fn: Any = None
    ) -> Optional[Tuple[bytes, bool, int, Optional[bytes]]]:
        """Return ``(root_digest_16b, rows_all_plain, version, row_digests_opt)`` in O(changed).

        Returns ``None`` if the budget is exceeded (so Python's truncation path
        and warning fire identically to a plain ``list``).

        The returned ``root_digest_16b`` is **bit-for-bit identical** to
        ``djust._rust.structural_digest(list(self), budget)``.
        """
        from ._rust import combine_row_digests, digest_row

        n = list.__len__(self)

        # Incremental path: we already have a synchronized per-row digest buffer,
        # no bulk overflow occurred, and no full escape occurred.
        if (
            self._row_digests is not None
            and self._row_plain is not None
            and self._row_nodes is not None
            and self._digest_budget == budget
            and not self._ops_overflow
            and not self._fully_escaped
            and _per_turn.on("keyed_list_deltas")
        ):
            row_digests = self._row_digests
            row_plain = self._row_plain
            row_nodes = self._row_nodes
            changed_any = False
            row: Any = None

            # 1. Apply pending structural ops recorded via patch/insert/remove.
            if self._pending_ops:
                ops = self._pending_ops
                self._pending_ops = []
                for kind, idx, row in ops:
                    if kind == "replace":
                        res = digest_row(row, budget, identity_fn)
                        if res is None:
                            return self._rebuild_full_digest(budget, identity_fn)
                        d_bytes, nodes_used, is_plain = res
                        old_nodes = row_nodes[idx]
                        self._total_nodes += nodes_used - old_nodes
                        if self._total_nodes > budget:
                            self._reset_digest_cache()
                            return None
                        off = idx * 16
                        if row_digests[off : off + 16] != d_bytes:
                            row_digests[off : off + 16] = d_bytes
                            changed_any = True
                        row_plain[idx] = 1 if is_plain else 0
                        row_nodes[idx] = nodes_used
                    elif kind == "insert":
                        res = digest_row(row, budget, identity_fn)
                        if res is None:
                            return self._rebuild_full_digest(budget, identity_fn)
                        d_bytes, nodes_used, is_plain = res
                        self._total_nodes += nodes_used
                        if self._total_nodes > budget:
                            self._reset_digest_cache()
                            return None
                        off = idx * 16
                        row_digests[off:off] = d_bytes
                        row_plain.insert(idx, 1 if is_plain else 0)
                        row_nodes.insert(idx, nodes_used)
                        changed_any = True
                    elif kind == "remove":
                        old_nodes = row_nodes.pop(idx)
                        self._total_nodes -= old_nodes
                        off = idx * 16
                        del row_digests[off : off + 16]
                        del row_plain[idx]
                        changed_any = True
                del ops
                row = None
                if len(row_nodes) != n:
                    return self._rebuild_full_digest(budget, identity_fn)

            # 2. Re-hash any escaped indices whose row reference left KeyedList
            # (catches direct in-place writes like `self.items[500]["qty"] += 1`).
            if self._escaped_indices:
                escaped = [i for i in sorted(self._escaped_indices) if i < n]
                self._keep_shared(escaped)
                for idx in escaped:
                    row = list.__getitem__(self, idx)
                    res = digest_row(row, budget, identity_fn)
                    if res is None:
                        return self._rebuild_full_digest(budget, identity_fn)
                    d_bytes, nodes_used, is_plain = res
                    old_nodes = row_nodes[idx]
                    self._total_nodes += nodes_used - old_nodes
                    if self._total_nodes > budget:
                        self._reset_digest_cache()
                        return None
                    off = idx * 16
                    if row_digests[off : off + 16] != d_bytes:
                        row_digests[off : off + 16] = d_bytes
                        changed_any = True
                        # Record this in-place mutation in `_delta_log` so Rust
                        # sync still sends only this 1 row instead of the full list!
                        self._version += 1
                        if len(self._delta_log) >= _MAX_TURN_LOG:
                            self._delta_log.clear()
                            self._delta_base_version = self._version
                            self._log_overflow_version = self._version
                        else:
                            self._delta_log.append((self._version, "replace", idx, row))
                    row_plain[idx] = 1 if is_plain else 0
                    row_nodes[idx] = nodes_used

            if changed_any or self._root_digest is None:
                combined = combine_row_digests(row_digests)
                if combined is None:
                    return self._rebuild_full_digest(budget, identity_fn)
                self._root_digest = combined
            self._digest_version = self._version
            rows_all_plain = 0 not in row_plain
            return self._root_digest, rows_all_plain, self._version, None

        return self._rebuild_full_digest(budget, identity_fn)

    def _keep_shared(self, indices: Iterable[int]) -> None:
        """Keep as escaped only the rows of *indices* that something else refers to.

        Call it before hashing: a row found private cannot change until it is handed
        out again, which marks it again.
        """
        self._escaped_indices = set()
        self._fully_escaped = False
        logged: Dict[int, int] = {}
        for entry in self._delta_log:
            logged[id(entry[3])] = logged.get(id(entry[3]), 0) + 1
        get = functools.partial(list.__getitem__, self)
        for i in indices:
            if type(get(i)) in _ATOMS:
                continue
            holders = getrefcount(get(i)) - logged.get(id(get(i)), 0)
            if holders > _ONE_HOLDER or not _items_private(get(i), 0):
                self._mark_escaped(i)
                if self._fully_escaped:
                    return

    def _reset_digest_cache(self) -> None:
        self._row_digests = None
        self._row_plain = None
        self._row_nodes = None
        self._root_digest = None
        self._digest_version = -1

    def _rebuild_full_digest(
        self, budget: int, identity_fn: Any = None
    ) -> Optional[Tuple[bytes, bool, int, Optional[bytes]]]:
        from ._rust import digest_list_rows

        before = self._root_digest
        self._pending_ops.clear()
        self._keep_shared(range(list.__len__(self)))
        out = digest_list_rows(self, budget, identity_fn)
        if out is None:
            self._reset_digest_cache()
            return None
        digest_bytes, total_nodes, row_digests_bytes, row_plain_bytes, row_nodes = out
        if before is not None and before != digest_bytes:
            # Rows may have changed without a logged operation: no delta spans this.
            self._version += 1
            self._delta_log.clear()
            self._delta_base_version = self._version
            self._log_overflow_version = self._version
        n = list.__len__(self)
        if len(row_digests_bytes) != 16 * n or len(row_plain_bytes) != n:
            self._reset_digest_cache()
            return None

        self._row_digests = bytearray(row_digests_bytes)
        self._row_plain = bytearray(row_plain_bytes)
        self._row_nodes = list(row_nodes)
        self._total_nodes = total_nodes
        self._root_digest = digest_bytes
        self._digest_version = self._version
        self._digest_budget = budget
        self._ops_overflow = False
        all_plain = 0 not in self._row_plain
        return digest_bytes, all_plain, self._version, row_digests_bytes

    @_locked
    def _deltas_between(
        self, pre_version: int, post_version: int
    ) -> Optional[List[Tuple[str, int, Any]]]:
        """Return ordered ``(kind, index, row)`` ops applied between *pre_version* and *post_version*.

        Returns ``None`` if a bulk invalidation or log overflow occurred in that window
        (caller falls back to full list sync).
        """
        if pre_version < 0 or post_version < pre_version:
            return None
        if pre_version == post_version:
            return []
        if self._log_overflow_version > pre_version or pre_version < self._delta_base_version:
            return None
        ops: List[Tuple[str, int, Any]] = []
        for ver, kind, idx, row in self._delta_log:
            if pre_version < ver <= post_version:
                ops.append((kind, idx, row))
        # Trim history before `post_version` once read so the log stays tiny.
        if len(self._delta_log) > 64:
            self._delta_log = [e for e in self._delta_log if e[0] > pre_version]
            self._delta_base_version = pre_version
        return ops


def raw_iter(seq: Any) -> Any:
    """Iterate *seq* without marking a :class:`KeyedList` as escaped (#4528).

    For framework read-only inspection passes (model checks, SafeString scans,
    component-id scans, serialization) that never mutate elements.
    """
    if type(seq) is KeyedList:
        return list.__iter__(seq)
    return iter(seq)
