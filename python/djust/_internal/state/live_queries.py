"""Live queries: a view with ``live_queries = True`` renders again when its tables are written.

djust already records, per view, which tables its renders read
(:mod:`djust._internal.state.held_rows`). This module is the other half: it notices every write
any code in the project commits, and refreshes the live views that read those
tables, in this process and in the others. Off unless ``DJUST_CONFIG["live_queries"]`` is
true, and then only for views that ask for it.

The path of one write:

1. **Noticed.** The execute wrapper of ``_held_rows`` hands every write statement
   to :func:`note_write`, whoever ran it: a view, an HTTP request, a task, a
   management command. It is reported after its transaction commits, and never if
   that rolls back. When views declare ``live_queries_scope`` (or
   ``DJUST_CONFIG["live_queries_scope_columns"]`` is configured), scope column
   values are extracted and hashed so only matching views wake; any unscoped,
   raw, or bulk write falls back to table-wide invalidation.
2. **Batched.** One daemon thread per process (:class:`_Dispatcher`) collects what
   was written for :data:`_BATCH_S`, so a loop of a thousand saves is a handful of
   batches and the writer only adds to a set.
3. **Carried.** The batch goes to this process's live views, and over the channel
   layer to one listener per other process (:class:`_Listener`), which does the
   same there. It carries table names and opaque scope hashes — never row data.
   With ``DJUST_CONFIG["live_queries_pg_notify"]`` enabled, PostgreSQL
   ``LISTEN/NOTIFY`` events from triggers, ``ON DELETE CASCADE``, and external
   writers are bridged into the same delivery path.
4. **Matched.** A view wakes when the tables meet its read set and (when scoped)
   its scope hashes meet the write's scope hashes. A read set that is UNKNOWN
   wakes on every write, and a write to UNKNOWN tables wakes every view: the rule
   of ``_held_rows``, which refreshes too much rather than too little. A view
   that names its tables (``live_queries = [Order]``) wakes for those and no
   others.
5. **Refreshed.** The view runs an ordinary server-push turn (``_on_live_change``):
   authorized afresh, under the render lock, after the user's own events, sending
   only what changed. At most one per ``live_queries_interval`` seconds and view, and at
   most :data:`_CONCURRENT_REFRESHES` at once per event loop.

A write that lands between a view's first read and its registration is in
:data:`_recent`, which registration consults, so it is not lost.
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import enum
import functools
import hashlib
import logging
import os
import re
import threading
import time
import uuid
import weakref
from typing import Any, Deque, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Set, Tuple


logger = logging.getLogger(__name__)

#: The ``DJUST_CONFIG`` key that turns live queries on.
CONFIG_KEY = "live_queries"
#: Optional ``DJUST_CONFIG`` key naming scope columns for worker processes that never mount views.
SCOPE_COLUMNS_CONFIG_KEY = "live_queries_scope_columns"
#: Optional ``DJUST_CONFIG`` key bridging PostgreSQL LISTEN/NOTIFY channels into live queries.
PG_NOTIFY_CONFIG_KEY = "live_queries_pg_notify"
#: Default PostgreSQL NOTIFY channel when ``DJUST_CONFIG["live_queries_pg_notify"] = True``.
DEFAULT_PG_NOTIFY_CHANNEL = "djust_live_queries"
#: The channel-layer group with one member per process that shows live views.
GROUP = "djust_live_queries"
#: Seconds a batch stays open after its first write.
_BATCH_S = 0.01
#: Seconds of batches kept for a view that registers after it read.
_RECENT_S = 60.0
_RECENT_LIMIT = 512
#: Refreshes running at once on one event loop: a popular table must not keep user
#: events waiting behind every page that shows it.
_CONCURRENT_REFRESHES = 4
#: A listener renews its group membership well inside ``channels_redis``' one-day expiry.
_RENEW_S = 3600.0
_RETRY_S = 1.0
#: Maximum distinct scope hashes kept per ``(table, column)`` in one batch before
#: collapsing to a table-wide invalidation so wire payloads stay small.
_MAX_SCOPE_HASHES = 64
#: Cap per-table signal hints in thread-local storage if a save/delete raises mid-flight.
_MAX_HINTS_PER_TABLE = 512

#: This process, in the messages it sends: a listener ignores its own.
_process_token = uuid.uuid4().hex

#: ``django.contrib.auth.user_logged_in`` writes this on every login. A page that
#: shows the user's name reads that table, and must not refresh for it.
_LAST_LOGIN = re.compile(
    r'\s*UPDATE\s+["`]\w+["`]\s+SET\s+["`]last_login["`]\s*=\s*[^,]+?\s+WHERE\s'
)
_TABLE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_MISSING = object()

#: Frozen per-table scope map carried on :class:`Change`:
#: ``((table, ((col, frozenset_of_hashes), ...)), ...)``.
#: A table absent from ``scopes`` (or a column absent for that table) is unscoped
#: (table-wide for that column).
ScopeItems = Tuple[Tuple[str, Tuple[Tuple[str, FrozenSet[str]], ...]], ...]


class Change(NamedTuple):
    """What one or more committed writes touched."""

    tables: FrozenSet[str]
    #: A write whose table is UNKNOWN was among them.
    unknown: bool = False
    #: Tables written only by one view's own turn, which renders them itself.
    own: Tuple[Tuple[str, Any], ...] = ()
    #: Writes may have been missed (the listener was away): every live view reads
    #: again, one that names its tables too. ``unknown`` alone does not reach those.
    missed: bool = False
    #: Optional per-table, per-column opaque scope hashes. Any table or column not
    #: present here falls back to table-wide matching.
    scopes: ScopeItems = ()
    #: Monotonic timestamp of the latest local commit in this batch (``None`` for remote/NOTIFY).
    committed_at: Optional[float] = None


# ---------------------------------------------------------------------------
# On or off, config helpers
# ---------------------------------------------------------------------------

_enabled: Optional[bool] = None
_config_scope_cols: Optional[FrozenSet[str]] = None
_pg_notify_cache: Optional[Dict[str, FrozenSet[str]]] = None
#: Scope column names seen on live views registered in this process.
_seen_scope_cols: Set[str] = set()
#: Models whose ``pre_save``/``post_save``/``pre_delete``/``post_delete`` signals are connected.
_connected_scope_models: Set[type] = set()
_scope_signal_lock = threading.Lock()


def enabled() -> bool:
    """Whether this process reports its writes and refreshes its live views."""
    global _enabled
    if _enabled is None:
        from djust.config import get_djust_config

        _enabled = bool(get_djust_config().get(CONFIG_KEY, False))
    return _enabled


def _configured_scope_columns() -> FrozenSet[str]:
    """Scope columns declared via ``DJUST_CONFIG['live_queries_scope_columns']``."""
    global _config_scope_cols
    if _config_scope_cols is None:
        from djust.config import get_djust_config

        raw = get_djust_config().get(SCOPE_COLUMNS_CONFIG_KEY, None)
        if not raw:
            _config_scope_cols = frozenset()
        elif isinstance(raw, str):
            _config_scope_cols = frozenset({raw.lower()})
        else:
            _config_scope_cols = frozenset(str(c).lower() for c in raw if isinstance(c, str) and c)
        if _config_scope_cols and enabled():
            _ensure_scope_signals(_config_scope_cols)
    return _config_scope_cols


def _active_scope_columns() -> FrozenSet[str]:
    """All scope column names active in this process (views + config)."""
    cols = _configured_scope_columns()
    if not _seen_scope_cols:
        return cols
    return cols | frozenset(_seen_scope_cols)


def pg_notify_channels() -> Dict[str, FrozenSet[str]]:
    """Configured ``channel -> default tables`` map for ``DJUST_CONFIG['live_queries_pg_notify']``."""
    global _pg_notify_cache
    if _pg_notify_cache is None:
        from djust._internal.state import held_rows as _held_rows
        from djust.config import get_djust_config
        from djust.db.decorators import _validate_channel

        raw = get_djust_config().get(PG_NOTIFY_CONFIG_KEY, False)
        mapping: Dict[str, FrozenSet[str]] = {}
        if raw is True:
            mapping[DEFAULT_PG_NOTIFY_CHANNEL] = frozenset()
        elif isinstance(raw, str) and raw:
            _validate_channel(raw)
            mapping[raw] = frozenset()
        elif isinstance(raw, dict):
            for ch, target in raw.items():
                _validate_channel(ch)
                if not target:
                    mapping[ch] = frozenset()
                else:
                    items = (
                        (target,)
                        if isinstance(target, str) or hasattr(target, "_meta")
                        else tuple(target)
                    )
                    mapping[ch] = _held_rows.named_tables(items) or frozenset()
        elif isinstance(raw, (list, tuple, set, frozenset)):
            for ch in raw:
                if isinstance(ch, str) and ch:
                    _validate_channel(ch)
                    mapping[ch] = frozenset()
        _pg_notify_cache = mapping
    return _pg_notify_cache


def is_pg_notify_channel(channel: str) -> bool:
    """Whether ``channel`` is bridged into live queries."""
    return enabled() and channel in pg_notify_channels()


def has_pg_notify_bridge() -> bool:
    """Whether any Postgres LISTEN/NOTIFY channel is bridged into live queries."""
    return enabled() and bool(pg_notify_channels())


def _setting_changed(setting: str = "", **_kwargs: Any) -> None:
    global _enabled, _config_scope_cols, _pg_notify_cache
    if setting == "DJUST_CONFIG":
        _enabled = None
        _config_scope_cols = None
        _pg_notify_cache = None


def connect_settings() -> None:
    """Follow ``override_settings`` (``ready()``)."""
    from django.core.signals import setting_changed

    setting_changed.connect(_setting_changed, dispatch_uid="djust_live_queries_settings")


def _is_live(view: Any) -> bool:
    declared = getattr(view, "live_queries", False)
    return declared is not False and declared is not None


def live_nodes(view: Any) -> List[Any]:
    """The views of ``view``'s page that set ``live_queries``: itself or an embedded one."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    return [node for node in _held_rows._tree(view) if _is_live(node)]


def live_tables(view: Any) -> Optional[Tuple[bool, FrozenSet[str]]]:
    """What the views of the page ask for: ``None`` (not live), ``(False, {})`` for the
    tables the page reads, or ``(True, tables)`` when every live view names its own.

    The page is one unit, as it is for the writes of its own turns: a refresh
    is a turn of the page's view, whichever embedded view asked for it.
    """
    from djust._internal.state import held_rows as _held_rows  # imports this module

    nodes = live_nodes(view)
    if not nodes:
        return None
    named: set = set()
    for node in nodes:
        declared = node.live_queries
        if declared is True:
            return False, frozenset()
        if isinstance(declared, str) or hasattr(declared, "_meta"):
            declared = (declared,)
        named |= _held_rows.named_tables(tuple(declared)) or frozenset()
    return True, frozenset(named)


# ---------------------------------------------------------------------------
# Scopes: normalization, hashing, view declaration, and signal hints
# ---------------------------------------------------------------------------


_UUID_TEXT = re.compile(r"[0-9a-f]{8}-?([0-9a-f]{4}-?){3}[0-9a-f]{12}")
_INT_TEXT = re.compile(r"[+-]?[0-9]{1,40}")


def _normalize_scope_value(value: Any) -> Optional[str]:
    """Convert a scalar scope value (int/str/UUID/Model/TenantInfo/bool) to a canonical str.

    The view holds the Python value and the statement what the database takes: a UUID is 32
    hex digits on SQLite and MySQL, ``True`` may be ``1``, a text column may ignore case. So
    values that some database takes for equal come out equal. Two that are not may too, which
    wakes a page for nothing; the reverse would leave one stale.
    """
    if isinstance(value, enum.Enum):
        value = value.value
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, str):
        text = str(value).strip().casefold()
        if _UUID_TEXT.fullmatch(text):
            return text.replace("-", "")
        if _INT_TEXT.fullmatch(text):
            return str(int(text))
        return text
    if isinstance(value, uuid.UUID):
        return value.hex
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if hasattr(value, "_meta") and hasattr(value, "pk"):
        return _normalize_scope_value(value.pk)
    if type(value).__name__ == "TenantInfo" and hasattr(value, "id"):
        return _normalize_scope_value(value.id)
    return None


def scope_hash(column: str, value: Any) -> Optional[str]:
    """Opaque 16-hex-char hash of ``(column, value)`` for cross-process matching."""
    norm = _normalize_scope_value(value)
    if norm is None:
        return None
    digest = hashlib.sha256(f"{column.lower()}\x00{norm}".encode("utf-8")).hexdigest()
    return digest[:16]


def _hashes_for_values(column: str, raw: Any) -> Optional[FrozenSet[str]]:
    """Convert a scalar or collection of scope values into a non-empty frozenset of hashes."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set, frozenset)):
        hashes: Set[str] = set()
        for item in raw:
            h = scope_hash(column, item)
            if h is None:
                return None
            hashes.add(h)
        return frozenset(hashes) if hashes else None
    h = scope_hash(column, raw)
    return frozenset({h}) if h is not None else None


def _resolve_view_attr(view: Any, col: str) -> Any:
    """Resolve a declared scope column name on ``view`` (e.g. ``tenant_id`` -> ``view.tenant_id``,
    ``view.tenant.pk``, or ``TenantMixin``'s ``view._tenant.id``)."""
    val = getattr(view, col, _MISSING)
    if val is not _MISSING and val is not None:
        return val
    if col.endswith("_id"):
        rel = getattr(view, col[:-3], _MISSING)
        if rel is not _MISSING and rel is not None:
            return rel
    if col == "tenant_id":
        tenant = getattr(view, "_tenant", None)
        if tenant is not None:
            return tenant
        import sys

        mod = sys.modules.get("djust.tenants.middleware")
        if mod is not None:
            return mod.get_current_tenant()
    return None


def _normalize_col_names(spec: Any) -> Tuple[str, ...]:
    if isinstance(spec, str):
        return (spec.lower(),)
    return tuple(str(c).lower() for c in spec if isinstance(c, str) and c)


def _node_declared_scope_columns(node: Any) -> FrozenSet[str]:
    """Column names declared by ``node.live_queries_scope`` (for write-side extraction)."""
    spec = getattr(node, "live_queries_scope", None)
    if not spec:
        return frozenset()
    if isinstance(spec, str):
        return frozenset({spec.lower()})
    if isinstance(spec, dict):
        cols: Set[str] = set()
        for col_spec in spec.values():
            cols.update(_normalize_col_names(col_spec))
        return frozenset(cols)
    if isinstance(spec, (list, tuple, set, frozenset)):
        cols = set()
        for item in spec:
            if isinstance(item, str):
                cols.add(item.lower())
            elif isinstance(item, tuple) and len(item) == 2:
                cols.update(_normalize_col_names(item[1]))
        return frozenset(cols)
    return frozenset()


def _node_scopes(
    node: Any,
) -> Optional[Tuple[Dict[str, FrozenSet[str]], Dict[str, Dict[str, FrozenSet[str]]]]]:
    """Return ``(default_col_hashes, per_table_col_hashes)`` for one live node, or ``None`` if unscoped."""
    from djust._internal.state import held_rows as _held_rows

    getter = getattr(node, "get_live_queries_scope", None)
    if callable(getter):
        raw = getter()
        if not raw:
            return None
        if isinstance(raw, dict):
            # Distinguish ``{"tenant_id": 1}`` from ``{Order: {"tenant_id": 1}}``.
            if all(isinstance(k, str) and not isinstance(v, dict) for k, v in raw.items()):
                default_map: Dict[str, FrozenSet[str]] = {}
                for col, val in raw.items():
                    hashes = _hashes_for_values(col, val)
                    if hashes is None:
                        return None
                    default_map[col.lower()] = hashes
                return (default_map, {}) if default_map else None
            per_table: Dict[str, Dict[str, FrozenSet[str]]] = {}
            for target, col_vals in raw.items():
                if not isinstance(col_vals, dict):
                    return None
                tbls = _held_rows.named_tables((target,))
                if not tbls:
                    continue
                col_map: Dict[str, FrozenSet[str]] = {}
                for col, val in col_vals.items():
                    hashes = _hashes_for_values(col, val)
                    if hashes is None:
                        return None
                    col_map[col.lower()] = hashes
                for t in tbls:
                    per_table[t] = col_map
            return ({}, per_table) if per_table else None
        return None

    spec = getattr(node, "live_queries_scope", None)
    if not spec:
        return None

    def _resolve_cols(cols: Iterable[str]) -> Optional[Dict[str, FrozenSet[str]]]:
        resolved: Dict[str, FrozenSet[str]] = {}
        for col in cols:
            hashes = _hashes_for_values(col, _resolve_view_attr(node, col))
            if hashes is None:
                return None
            resolved[col] = hashes
        return resolved if resolved else None

    if isinstance(spec, str):
        default_map_opt = _resolve_cols((spec.lower(),))
        return (default_map_opt, {}) if default_map_opt else None
    if isinstance(spec, dict):
        per_table = {}
        for target, col_spec in spec.items():
            tbls = _held_rows.named_tables((target,))
            if not tbls:
                continue
            resolved = _resolve_cols(_normalize_col_names(col_spec))
            if resolved is None:
                continue  # fall back to unscoped for this table
            for t in tbls:
                per_table[t] = resolved
        return ({}, per_table) if per_table else None
    if isinstance(spec, (list, tuple, set, frozenset)):
        items = list(spec)
        if items and all(isinstance(x, str) for x in items):
            default_map_opt = _resolve_cols(_normalize_col_names(items))
            return (default_map_opt, {}) if default_map_opt else None
        per_table = {}
        for item in items:
            if not (isinstance(item, tuple) and len(item) == 2):
                return None
            target, col_spec = item
            tbls = _held_rows.named_tables((target,))
            if not tbls:
                continue
            resolved = _resolve_cols(_normalize_col_names(col_spec))
            if resolved is None:
                continue
            for t in tbls:
                per_table[t] = resolved
        return ({}, per_table) if per_table else None
    return None


def live_scopes(view: Any) -> Optional[Dict[Optional[str], Dict[str, FrozenSet[str]]]]:
    """Resolved scope requirements for ``view``'s page: ``table (or None for default) -> col -> hashes``.

    Returns ``None`` when the page is unscoped (e.g. no ``live_queries_scope`` declared, or
    any live node on the page is unscoped for default tables).
    """
    nodes = live_nodes(view)
    if not nodes:
        return None
    node_specs = [_node_scopes(n) for n in nodes]
    if all(s is None for s in node_specs):
        return None
    # Single-node fast path (the 99% case).
    if len(node_specs) == 1:
        default_map, per_table = node_specs[0]  # type: ignore[misc]
        out: Dict[Optional[str], Dict[str, FrozenSet[str]]] = {}
        if default_map:
            out[None] = default_map
        for tbl, cols in per_table.items():
            out[tbl] = cols
        return out or None
    # Multi-node page (embedded live views): fail-closed — if any node is unscoped, the page
    # must stay unscoped so the unscoped node never misses an update.
    if any(s is None for s in node_specs):
        return None
    merged_default: Optional[Dict[str, Set[str]]] = {}
    merged_tables: Dict[str, Dict[str, Set[str]]] = {}
    for default_map, per_table in node_specs:  # type: ignore[misc]
        if default_map:
            if merged_default is not None:
                for col, hs in default_map.items():
                    merged_default.setdefault(col, set()).update(hs)
        else:
            merged_default = None
        for tbl, cols in per_table.items():
            entry = merged_tables.setdefault(tbl, {})
            for col, hs in cols.items():
                entry.setdefault(col, set()).update(hs)
    out = {}
    if merged_default:
        out[None] = {col: frozenset(hs) for col, hs in merged_default.items()}
    for tbl, cols in merged_tables.items():
        out[tbl] = {col: frozenset(hs) for col, hs in cols.items()}
    return out or None


# Thread-local hints populated by pre_save / pre_delete on explicitly scoped models so
# ``save()`` and ``instance.delete()`` (whose WHERE carries only the PK) stay scoped without
# issuing extra SELECTs. A hint is the scope the row is in *now*, so it needs the value the
# instance was loaded with (``_LOADED_ATTR``); without one, or when the instance has another
# value since, there is no hint and the write is table-wide.
_signal_hints = threading.local()
#: On an instance of a scoped model: ``column -> value`` as last read from or saved to its row.
_LOADED_ATTR = "_djust_lq_loaded"
#: Seconds a hint counts. A save that raised leaves its own behind.
_HINT_S = 10.0


def _hint_store(kind: str) -> Dict[str, Dict[Tuple[str, str], Tuple[float, Dict[str, str]]]]:
    store = getattr(_signal_hints, kind, None)
    if store is None:
        store = {}
        setattr(_signal_hints, kind, store)
    return store


def _held_scope_values(instance: Any) -> Dict[str, Any]:
    """``column -> value`` of the scope columns ``instance`` holds (not the deferred ones)."""
    held = instance.__dict__
    active = _active_scope_columns()
    return {
        field.column.lower(): held[field.attname]
        for field in type(instance)._meta.concrete_fields
        if field.attname in held and field.column.lower() in active
    }


def _instance_scope_values(instance: Any) -> Dict[str, str]:
    """``column -> scope hash`` for the columns whose value is still the one of its row."""
    loaded = instance.__dict__.get(_LOADED_ATTR)
    if not loaded or instance._state.adding:
        return {}
    found: Dict[str, str] = {}
    for col, value in _held_scope_values(instance).items():
        h = scope_hash(col, value)
        if h is not None and h == scope_hash(col, loaded.get(col)):
            found[col] = h
    return found


def _record_signal_hint(kind: str, sender: type, instance: Any) -> None:
    if not enabled():
        return
    active = _active_scope_columns()
    if not active:
        return
    pk_field = sender._meta.pk
    if pk_field is None:
        return
    pk_norm = _normalize_scope_value(getattr(instance, pk_field.attname, None))
    if pk_norm is None:
        return
    vals = _instance_scope_values(instance)
    if not vals:
        return
    table = sender._meta.db_table.lower()
    table_hints = _hint_store(kind).setdefault(table, {})
    if len(table_hints) >= _MAX_HINTS_PER_TABLE:
        table_hints.clear()
    table_hints[(pk_field.column.lower(), pk_norm)] = (time.monotonic(), vals)


def _clear_signal_hint(kind: str, sender: type, instance: Any) -> None:
    pk_field = sender._meta.pk
    if pk_field is None:
        return
    pk_norm = _normalize_scope_value(getattr(instance, pk_field.attname, None))
    if pk_norm is None:
        return
    table = sender._meta.db_table.lower()
    table_hints = _hint_store(kind).get(table)
    if table_hints:
        table_hints.pop((pk_field.column.lower(), pk_norm), None)


def _on_post_init(sender: type, instance: Any, **_kwargs: Any) -> None:
    # Runs for every row of a scoped model that is read: keep it to this.
    instance.__dict__[_LOADED_ATTR] = _held_scope_values(instance)


def _on_pre_save(sender: type, instance: Any, **_kwargs: Any) -> None:
    _record_signal_hint("saves", sender, instance)


def _on_post_save(
    sender: type,
    instance: Any,
    created: bool = False,
    using: Optional[str] = None,
    update_fields: Optional[FrozenSet[str]] = None,
    **_kwargs: Any,
) -> None:
    _clear_signal_hint("saves", sender, instance)
    held = _held_scope_values(instance)
    if held == instance.__dict__.get(_LOADED_ATTR) and not created:
        return
    from django.db import connections

    if created or (update_fields is None and not connections[using or "default"].in_atomic_block):
        instance.__dict__[_LOADED_ATTR] = held
    else:
        # The move may be rolled back, or was not part of this save: the row's scope is unknown.
        instance.__dict__.pop(_LOADED_ATTR, None)


def _on_pre_delete(sender: type, instance: Any, **_kwargs: Any) -> None:
    _record_signal_hint("deletes", sender, instance)


def _on_post_delete(sender: type, instance: Any, **_kwargs: Any) -> None:
    _clear_signal_hint("deletes", sender, instance)


def _ensure_scope_signals(cols: FrozenSet[str], explicit_models: Iterable[type] = ()) -> None:
    """Connect save/delete hint signals ONLY on models that actually carry a scope column.

    Never connects with ``sender=None``, so unscoped models keep Django's ``can_fast_delete``
    and pay zero signal overhead.
    """
    if not cols:
        return
    from django.apps import apps
    from django.db.models.signals import post_delete, post_init, post_save, pre_delete, pre_save

    candidates: List[type] = list(explicit_models)
    if apps.ready:
        candidates.extend(apps.get_models())
    with _scope_signal_lock:
        for model in candidates:
            if model in _connected_scope_models:
                continue
            model_cols = {f.column.lower() for f in model._meta.concrete_fields}
            if not (model_cols & cols):
                continue
            table = model._meta.db_table.lower()
            post_init.connect(
                _on_post_init, sender=model, dispatch_uid=f"djust_lq_postinit_{table}"
            )
            pre_save.connect(_on_pre_save, sender=model, dispatch_uid=f"djust_lq_presave_{table}")
            post_save.connect(
                _on_post_save, sender=model, dispatch_uid=f"djust_lq_postsave_{table}"
            )
            pre_delete.connect(
                _on_pre_delete, sender=model, dispatch_uid=f"djust_lq_predel_{table}"
            )
            post_delete.connect(
                _on_post_delete, sender=model, dispatch_uid=f"djust_lq_postdel_{table}"
            )
            _connected_scope_models.add(model)


def _register_view_scope_columns(view: Any) -> None:
    """Track scope columns declared by ``view`` (and its embedded live views) for extraction."""
    cols: Set[str] = set()
    models: List[type] = []
    for node in live_nodes(view):
        cols.update(_node_declared_scope_columns(node))
        getter = getattr(node, "get_live_queries_scope", None)
        if callable(getter):
            try:
                raw = getter()
            except Exception:  # noqa: BLE001
                raw = None
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        cols.update(str(c).lower() for c in v if isinstance(c, str))
                        if hasattr(k, "_meta"):
                            models.append(k)
                    elif isinstance(k, str):
                        cols.add(k.lower())
        declared = getattr(node, "live_queries", None)
        if hasattr(declared, "_meta"):
            models.append(declared)
        elif isinstance(declared, (list, tuple, set, frozenset)):
            models.extend(x for x in declared if hasattr(x, "_meta"))
    if cols:
        _seen_scope_cols.update(cols)
        _ensure_scope_signals(frozenset(cols), models)


# ---------------------------------------------------------------------------
# Lightweight O(N) SQL scope extractor (fail-closed)
# ---------------------------------------------------------------------------

_SQL_KEYWORDS = frozenset(
    {
        "INSERT",
        "INTO",
        "VALUES",
        "UPDATE",
        "SET",
        "DELETE",
        "FROM",
        "WHERE",
        "AND",
        "OR",
        "NOT",
        "IN",
        "RETURNING",
        "ON",
        "CONFLICT",
        "SELECT",
        "NULL",
        "TRUE",
        "FALSE",
        "DEFAULT",
    }
)


def _tokenize_sql(sql: str) -> List[Tuple[str, Any]]:
    """Linear-time SQL tokenizer capturing identifiers, literals, punctuation, and bind params."""
    tokens: List[Tuple[str, Any]] = []
    i, n = 0, len(sql)
    pos_idx = 0
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "'":
            j = i + 1
            buf: List[str] = []
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    j += 1
                    break
                buf.append(sql[j])
                j += 1
            tokens.append(("str", "".join(buf)))
            i = j
            continue
        if ch in ('"', "`"):
            quote = ch
            j = i + 1
            buf = []
            while j < n:
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        buf.append(quote)
                        j += 2
                        continue
                    j += 1
                    break
                buf.append(sql[j])
                j += 1
            tokens.append(("ident", "".join(buf).lower()))
            i = j
            continue
        if ch == "%" and i + 1 < n:
            nxt = sql[i + 1]
            if nxt == "s":
                tokens.append(("param", pos_idx))
                pos_idx += 1
                i += 2
                continue
            if nxt == "(":
                close = sql.find(")s", i + 2)
                if close != -1:
                    tokens.append(("named", sql[i + 2 : close]))
                    i = close + 2
                    continue
            if nxt == "%":
                i += 2
                continue
        if ch == "?":
            tokens.append(("param", pos_idx))
            pos_idx += 1
            i += 1
            continue
        if ch == "$" and i + 1 < n and sql[i + 1].isdigit():
            j = i + 1
            while j < n and sql[j].isdigit():
                j += 1
            tokens.append(("param", int(sql[i + 1 : j]) - 1))
            i = j
            continue
        if ch == ":" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            tokens.append(("named", sql[i + 1 : j]))
            i = j
            continue
        if ch in "(),.=":
            tokens.append(("punct", ch))
            i += 1
            continue
        if ch.isdigit() or (ch == "-" and i + 1 < n and sql[i + 1].isdigit()):
            j = i + 1
            while j < n and (sql[j].isdigit() or sql[j] == "."):
                j += 1
            raw_num = sql[i:j]
            tokens.append(("num", raw_num))
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            upper = word.upper()
            if upper in _SQL_KEYWORDS:
                tokens.append(("kw", upper))
            else:
                tokens.append(("ident", word.lower()))
            i = j
            continue
        # Other operators (!=, <, >, +, etc.)
        tokens.append(("op", ch))
        i += 1
    return tokens


def _resolve_value_token(tok: Tuple[str, Any], params: Any) -> Tuple[bool, Any]:
    """Resolve a literal or parameter token against ``params`` -> ``(ok, value)``."""
    kind, val = tok
    if kind == "param":
        if isinstance(params, (list, tuple)) and 0 <= val < len(params):
            return True, params[val]
        return False, None
    if kind == "named":
        if isinstance(params, dict) and val in params:
            return True, params[val]
        return False, None
    if kind == "str":
        return True, val
    if kind == "num":
        return (False, None) if "." in val else (True, val)
    if kind == "kw":
        if val == "TRUE":
            return True, True
        if val == "FALSE":
            return True, False
    return False, None


def _col_name_at(tokens: List[Tuple[str, Any]], idx: int) -> Tuple[Optional[str], int]:
    """Parse ``col`` or ``tbl.col`` or ``schema.tbl.col`` at ``idx`` -> ``(col_lower, next_idx)``."""
    if idx >= len(tokens) or tokens[idx][0] != "ident":
        return None, idx
    name = tokens[idx][1]
    j = idx + 1
    while j + 1 < len(tokens) and tokens[j] == ("punct", ".") and tokens[j + 1][0] == "ident":
        name = tokens[j + 1][1]
        j += 2
    return name, j


def _unwrap_parens(segment: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
    """Strip matching outer parentheses enclosing the entire ``segment``."""
    while len(segment) >= 2 and segment[0] == ("punct", "(") and segment[-1] == ("punct", ")"):
        depth = 0
        wraps = True
        for k, tok in enumerate(segment):
            if tok == ("punct", "("):
                depth += 1
            elif tok == ("punct", ")"):
                depth -= 1
                if depth == 0 and k < len(segment) - 1:
                    wraps = False
                    break
        if wraps and depth == 0:
            segment = segment[1:-1]
        else:
            break
    return segment


def _extract_where_conjuncts(
    where_tokens: List[Tuple[str, Any]], params: Any
) -> Dict[str, Set[str]]:
    """Extract positive ``col = val`` and ``col IN (v1, ...)`` equalities from top-level ANDs.

    Returns ``col_lower -> set of normalized string values``. Any top-level ``OR`` causes
    an empty result (fail-closed).
    """
    where_tokens = _unwrap_parens(where_tokens)
    if not where_tokens:
        return {}
    # Split on depth-0 AND; abort on depth-0 OR.
    parts: List[List[Tuple[str, Any]]] = []
    cur: List[Tuple[str, Any]] = []
    depth = 0
    for tok in where_tokens:
        if tok == ("punct", "("):
            depth += 1
            cur.append(tok)
        elif tok == ("punct", ")"):
            depth -= 1
            cur.append(tok)
        elif depth == 0 and tok == ("kw", "OR"):
            return {}
        elif depth == 0 and tok == ("kw", "AND"):
            if cur:
                parts.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        parts.append(cur)

    found: Dict[str, Set[str]] = {}
    for part in parts:
        sub = _unwrap_parens(part)
        if not sub:
            continue
        # Recurse if a parenthesized conjunct is itself an AND-chain.
        has_top_and = False
        has_top_or = False
        d = 0
        for t in sub:
            if t == ("punct", "("):
                d += 1
            elif t == ("punct", ")"):
                d -= 1
            elif d == 0 and t == ("kw", "AND"):
                has_top_and = True
            elif d == 0 and t == ("kw", "OR"):
                has_top_or = True
        if has_top_or:
            continue
        if has_top_and:
            nested = _extract_where_conjuncts(sub, params)
            for col, vals in nested.items():
                found.setdefault(col, set()).update(vals)
            continue

        col, nxt = _col_name_at(sub, 0)
        if col is None or nxt >= len(sub):
            continue
        # Case A: ``col = <scalar>``
        if sub[nxt] == ("punct", "=") and nxt + 2 == len(sub):
            ok, val = _resolve_value_token(sub[nxt + 1], params)
            norm = _normalize_scope_value(val) if ok else None
            if norm is not None:
                found.setdefault(col, set()).add(norm)
        # Case B: ``col IN (<v1>, <v2>, ...)``
        elif (
            sub[nxt] == ("kw", "IN")
            and nxt + 3 <= len(sub)
            and sub[nxt + 1] == ("punct", "(")
            and sub[-1] == ("punct", ")")
        ):
            inner = sub[nxt + 2 : -1]
            vals_in: Set[str] = set()
            valid = bool(inner)
            expect_val = True
            for tok in inner:
                if expect_val:
                    ok, val = _resolve_value_token(tok, params)
                    norm = _normalize_scope_value(val) if ok else None
                    if norm is None:
                        valid = False
                        break
                    vals_in.add(norm)
                    expect_val = False
                else:
                    if tok != ("punct", ","):
                        valid = False
                        break
                    expect_val = True
            if valid and not expect_val and vals_in:
                found.setdefault(col, set()).update(vals_in)
    return found


def _extract_insert_scopes(
    tokens: List[Tuple[str, Any]],
    param_sets: List[Any],
    scope_cols: FrozenSet[str],
) -> Dict[str, FrozenSet[str]]:
    """Extract scope hashes from ``INSERT INTO tbl (c1, c2, ...) VALUES (...), (...)``."""
    # Find column list ``(c1, c2, ...)`` before ``VALUES``.
    try:
        vals_idx = tokens.index(("kw", "VALUES"))
    except ValueError:
        return {}
    # Walk backwards from VALUES to find the closing ')' of the column list.
    if vals_idx < 4 or tokens[vals_idx - 1] != ("punct", ")"):
        return {}
    open_idx = vals_idx - 2
    while open_idx >= 0 and tokens[open_idx] != ("punct", "("):
        open_idx -= 1
    if open_idx < 0:
        return {}
    col_tokens = tokens[open_idx + 1 : vals_idx - 1]
    cols: List[str] = []
    for k, tok in enumerate(col_tokens):
        if k % 2 == 0:
            if tok[0] != "ident":
                return {}
            cols.append(tok[1])
        elif tok != ("punct", ","):
            return {}
    target_positions = {col: idx for idx, col in enumerate(cols) if col in scope_cols}
    if not target_positions:
        return {}

    # Parse all VALUES tuples: ``(...), (...)`` stopping at ON CONFLICT / RETURNING / end.
    tuples: List[List[List[Tuple[str, Any]]]] = []
    i = vals_idx + 1
    n = len(tokens)
    while i < n:
        if tokens[i][0] == "kw" and tokens[i][1] in ("ON", "RETURNING"):
            break
        if tokens[i] != ("punct", "("):
            return {}
        i += 1
        row_exprs: List[List[Tuple[str, Any]]] = []
        expr: List[Tuple[str, Any]] = []
        depth = 0
        while i < n:
            tok = tokens[i]
            if tok == ("punct", "("):
                depth += 1
                expr.append(tok)
            elif tok == ("punct", ")"):
                if depth == 0:
                    row_exprs.append(expr)
                    i += 1
                    break
                depth -= 1
                expr.append(tok)
            elif tok == ("punct", ",") and depth == 0:
                row_exprs.append(expr)
                expr = []
            else:
                expr.append(tok)
            i += 1
        if len(row_exprs) != len(cols):
            return {}
        tuples.append(row_exprs)
        if i < n and tokens[i] == ("punct", ","):
            i += 1
        else:
            break
    if not tuples:
        return {}

    result: Dict[str, FrozenSet[str]] = {}
    for col, pos in target_positions.items():
        hashes: Set[str] = set()
        valid = True
        for params in param_sets:
            for row in tuples:
                cell = row[pos]
                if len(cell) != 1:
                    valid = False
                    break
                ok, val = _resolve_value_token(cell[0], params)
                h = scope_hash(col, val) if ok else None
                if h is None:
                    valid = False
                    break
                hashes.add(h)
                if len(hashes) > _MAX_SCOPE_HASHES:
                    valid = False
                    break
            if not valid:
                break
        if valid and hashes:
            result[col] = frozenset(hashes)
    return result


def _apply_pk_hints(
    table: str,
    kind: str,
    where_eq: Dict[str, Set[str]],
    scope_cols: FrozenSet[str],
) -> Dict[str, Set[str]]:
    """If ``where_eq`` targets PK(s) present in our ``pre_save``/``pre_delete`` hints,
    return ``col -> set of scope hashes`` for every column hinted on ALL targeted PKs."""
    table_hints = _hint_store(kind).get(table)
    if not table_hints:
        return {}
    # Identify the PK column from the stored hint keys ``(pk_col, pk_norm)``.
    pk_cols = {pk_col for pk_col, _pk in table_hints}
    hinted_out: Dict[str, Set[str]] = {}
    for pk_col in pk_cols:
        targeted_pks = where_eq.get(pk_col)
        if not targeted_pks:
            continue
        fresh = time.monotonic() - _HINT_S
        kept = [table_hints.get((pk_col, pk)) for pk in targeted_pks]
        per_pk = [hint[1] for hint in kept if hint is not None and hint[0] >= fresh]
        if len(per_pk) != len(kept):
            continue
        for col in scope_cols:
            hashes: Set[str] = set()
            complete = True
            for entry in per_pk:
                h = entry.get(col)
                if h is None:
                    complete = False
                    break
                hashes.add(h)
            if complete and hashes:
                hinted_out.setdefault(col, set()).update(hashes)
    return hinted_out


def _extract_update_scopes(
    tokens: List[Tuple[str, Any]],
    param_sets: List[Any],
    table: str,
    scope_cols: FrozenSet[str],
) -> Dict[str, FrozenSet[str]]:
    """Extract scope hashes from ``UPDATE tbl SET ... [WHERE ...]``."""
    try:
        set_idx = tokens.index(("kw", "SET"))
    except ValueError:
        return {}
    where_idx = next(
        (k for k in range(set_idx + 1, len(tokens)) if tokens[k] == ("kw", "WHERE")), -1
    )
    end_idx = next(
        (
            k
            for k in range(where_idx + 1 if where_idx != -1 else set_idx + 1, len(tokens))
            if tokens[k] == ("kw", "RETURNING")
        ),
        len(tokens),
    )
    set_tokens = tokens[set_idx + 1 : where_idx if where_idx != -1 else end_idx]
    where_tokens = tokens[where_idx + 1 : end_idx] if where_idx != -1 else []

    # Parse SET assignments split by depth-0 commas.
    set_assigns: List[Tuple[str, List[Tuple[str, Any]]]] = []
    cur: List[Tuple[str, Any]] = []
    depth = 0
    for tok in set_tokens:
        if tok == ("punct", "("):
            depth += 1
            cur.append(tok)
        elif tok == ("punct", ")"):
            depth -= 1
            cur.append(tok)
        elif tok == ("punct", ",") and depth == 0:
            if cur:
                col, nxt = _col_name_at(cur, 0)
                if col is not None and nxt < len(cur) and cur[nxt] == ("punct", "="):
                    set_assigns.append((col, cur[nxt + 1 :]))
            cur = []
        else:
            cur.append(tok)
    if cur:
        col, nxt = _col_name_at(cur, 0)
        if col is not None and nxt < len(cur) and cur[nxt] == ("punct", "="):
            set_assigns.append((col, cur[nxt + 1 :]))

    set_cols_map = {col: expr for col, expr in set_assigns if col in scope_cols}

    result: Dict[str, FrozenSet[str]] = {}
    for col in scope_cols:
        hashes: Set[str] = set()
        valid = True
        for params in param_sets:
            where_eq = _extract_where_conjuncts(where_tokens, params)
            hinted = _apply_pk_hints(table, "saves", where_eq, frozenset({col}))
            where_vals = where_eq.get(col)
            # Resolve SET value if the UPDATE assigns this scope column.
            set_hashes: Optional[Set[str]] = None
            if col in set_cols_map:
                expr = set_cols_map[col]
                if len(expr) != 1:
                    valid = False
                    break
                ok, val = _resolve_value_token(expr[0], params)
                h = scope_hash(col, val) if ok else None
                if h is None:
                    valid = False
                    break
                set_hashes = {h}

            if where_vals:
                for v in where_vals:
                    h = scope_hash(col, v)
                    if h is None:
                        valid = False
                        break
                    hashes.add(h)
                if set_hashes:
                    hashes.update(set_hashes)
            elif col in hinted:
                hashes.update(hinted[col])
                if set_hashes:
                    hashes.update(set_hashes)
            else:
                # No WHERE scope constraint and no matching pre_save PK hint:
                # fall back to table-wide (unscoped) invalidation.
                valid = False
                break
            if len(hashes) > _MAX_SCOPE_HASHES:
                valid = False
                break
        if valid and hashes:
            result[col] = frozenset(hashes)
    return result


def _extract_delete_scopes(
    tokens: List[Tuple[str, Any]],
    param_sets: List[Any],
    table: str,
    scope_cols: FrozenSet[str],
) -> Dict[str, FrozenSet[str]]:
    """Extract scope hashes from ``DELETE FROM tbl [WHERE ...]``."""
    where_idx = next((k for k, tok in enumerate(tokens) if tok == ("kw", "WHERE")), -1)
    if where_idx == -1:
        return {}
    end_idx = next(
        (k for k in range(where_idx + 1, len(tokens)) if tokens[k] == ("kw", "RETURNING")),
        len(tokens),
    )
    where_tokens = tokens[where_idx + 1 : end_idx]

    result: Dict[str, FrozenSet[str]] = {}
    for col in scope_cols:
        hashes: Set[str] = set()
        valid = True
        for params in param_sets:
            where_eq = _extract_where_conjuncts(where_tokens, params)
            where_vals = where_eq.get(col)
            if where_vals:
                for v in where_vals:
                    h = scope_hash(col, v)
                    if h is None:
                        valid = False
                        break
                    hashes.add(h)
            else:
                hinted = _apply_pk_hints(table, "deletes", where_eq, frozenset({col}))
                if col in hinted:
                    hashes.update(hinted[col])
                else:
                    valid = False
                    break
            if len(hashes) > _MAX_SCOPE_HASHES:
                valid = False
                break
        if valid and hashes:
            result[col] = frozenset(hashes)
    return result


@functools.lru_cache(maxsize=1024)
def _converted_columns(table: str) -> FrozenSet[str]:
    """Columns of ``table`` that a project's own field class writes: what the database takes
    (``"org_7"`` stored as ``7``) says nothing about the value a view holds, so a write is
    not scoped by them."""
    from django.apps import apps

    converted: Set[str] = set()
    for model in apps.get_models(include_auto_created=True):
        if model._meta.db_table.lower() != table.lower():
            continue
        for field in model._meta.concrete_fields:
            target: Any = field
            while target.remote_field is not None:
                target = target.target_field
            for method in ("get_prep_value", "get_db_prep_value", "get_db_prep_save"):
                owner = next(c for c in type(target).__mro__ if method in c.__dict__)
                if not owner.__module__.startswith("django."):
                    converted.add(field.column.lower())
    return frozenset(converted)


def _extract_write_scopes(
    sql: Any,
    params: Any,
    many: Any,
    tables: Optional[FrozenSet[str]],
) -> Dict[str, Dict[str, FrozenSet[str]]]:
    """Extract ``table -> col -> frozenset[scope_hash]`` for a write statement, or ``{}``."""
    if not tables or len(tables) != 1 or not isinstance(sql, str):
        return {}
    table = next(iter(tables))
    scope_cols = _active_scope_columns() - _converted_columns(table)
    if not scope_cols:
        return {}
    tokens = _tokenize_sql(sql)
    if not tokens:
        return {}
    param_sets: List[Any] = list(params) if many else [params]
    if not param_sets:
        return {}
    head = tokens[0]
    if head == ("kw", "INSERT"):
        cols = _extract_insert_scopes(tokens, param_sets, scope_cols)
    elif head == ("kw", "UPDATE"):
        cols = _extract_update_scopes(tokens, param_sets, table, scope_cols)
    elif head == ("kw", "DELETE"):
        cols = _extract_delete_scopes(tokens, param_sets, table, scope_cols)
    else:
        return {}
    return {table: cols} if cols else {}


def _freeze_scopes(raw: Dict[str, Dict[str, FrozenSet[str]]]) -> ScopeItems:
    return tuple(
        (tbl, tuple(sorted((col, frozenset(hs)) for col, hs in col_map.items() if hs)))
        for tbl, col_map in sorted(raw.items())
        if col_map
    )


# ---------------------------------------------------------------------------
# 1. Noticing a write
# ---------------------------------------------------------------------------


def note_write(
    connection: Any,
    sql: Any,
    tables: Optional[FrozenSet[str]],
    params: Any = None,
    many: Any = False,
) -> None:
    """A write statement succeeded on ``connection``: report it once it commits.

    Called by the ``_held_rows`` recorder for every write, only while :func:`enabled`.
    Never raises: the statement has run, and its caller must get its result.
    """
    from djust._internal.state import held_rows as _held_rows  # imports this module

    try:
        if tables is not None:
            tables = tables - _held_rows.ignored_tables() - _framework_tables()
            if not tables:
                return
            if isinstance(sql, str) and _LAST_LOGIN.match(sql):
                return
        origin = _held_rows.current_writer()
        scopes = _extract_write_scopes(sql, params, many, tables)
        frozen_scopes = _freeze_scopes(scopes)
        if not connection.in_atomic_block and connection.get_autocommit():
            _dispatcher.add(tables, origin, scopes)
            return
        hooks = connection.run_on_commit
        noted = getattr(connection, "_djust_live_noted", None)
        # Django replaces the hook list on commit and on any rollback, so what was noted is
        # valid for exactly as long as the list is the same object.
        if noted is None or noted[0] is not hooks:
            noted = connection._djust_live_noted = (hooks, set())
        key = (tables, frozen_scopes, origin, tuple(connection.savepoint_ids))
        if key in noted[1]:
            return
        noted[1].add(key)
        connection.on_commit(lambda: _dispatcher.add(tables, origin, scopes), robust=True)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        from djust._internal.exposure.diagnostics import log_failure

        log_failure(logger, exc, "Live queries: a write was not reported (%s)", type(exc).__name__)


def notify(
    tables: Any,
    *,
    scopes: Optional[Dict[str, Any]] = None,
) -> None:
    """Programmatically notify live queries that ``tables`` changed (optionally scoped).

    ``tables`` may be a model, a table name, or an iterable of them. ``scopes`` maps
    scope column names to a scalar value or iterable of values (e.g.
    ``{"tenant_id": [old_id, new_id]}``).
    """
    from djust._internal.state import held_rows as _held_rows

    if not enabled():
        return
    items = (tables,) if isinstance(tables, str) or hasattr(tables, "_meta") else tuple(tables)
    resolved = _held_rows.named_tables(items)
    if not resolved:
        return
    table_scopes: Dict[str, Dict[str, FrozenSet[str]]] = {}
    if scopes:
        col_hashes: Dict[str, FrozenSet[str]] = {}
        for col, raw_val in scopes.items():
            hs = _hashes_for_values(col, raw_val)
            if hs is not None:
                col_hashes[col.lower()] = hs
        if col_hashes:
            for t in resolved:
                table_scopes[t] = dict(col_hashes)
    _dispatcher.add(resolved, None, table_scopes)


_framework_tables_cache: Optional[FrozenSet[str]] = None


def _framework_tables() -> FrozenSet[str]:
    """djust's own tables (saved view state and the like): no page shows them."""
    global _framework_tables_cache
    if _framework_tables_cache is None:
        from django.apps import apps

        _framework_tables_cache = frozenset(
            model._meta.db_table.lower()
            for config in apps.get_app_configs()
            if config.name == "djust" or config.name.startswith("djust.")
            for model in config.get_models()
        )
    return _framework_tables_cache


# ---------------------------------------------------------------------------
# 2. Batching, and 3. carrying
# ---------------------------------------------------------------------------


class _Dispatcher:
    """The thread that turns writes into batches and hands them on."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._thread: Optional[threading.Thread] = None
        self._pid = 0
        #: ``table -> the one view that wrote it`` (a weakref), or ``None`` for anyone else.
        self._pending: Dict[Optional[str], Any] = {}
        #: ``table -> col -> set of scope hashes`` (a missing col means unscoped for that col).
        self._scopes: Dict[str, Dict[str, Set[str]]] = {}
        #: Latest commit timestamp seen in the open batch.
        self._batch_at: float = 0.0

    def add(
        self,
        tables: Optional[FrozenSet[str]],
        origin: Any = None,
        scopes: Optional[Dict[str, Dict[str, FrozenSet[str]]]] = None,
    ) -> None:
        """Tables were written (``None``: unknown ones) by ``origin``'s turn, or by anyone."""
        if self._pid != os.getpid():
            self._after_fork()
        commit_at = time.monotonic()
        with self._lock:
            self._batch_at = max(self._batch_at, commit_at)
            for table in (None,) if tables is None else tables:
                first_seen = table not in self._pending
                if not first_seen and self._pending[table] is not origin:
                    self._pending[table] = None
                else:
                    self._pending[table] = origin
                if table is not None:
                    incoming = (scopes or {}).get(table) or {}
                    if first_seen:
                        self._scopes[table] = {
                            col: set(hs)
                            for col, hs in incoming.items()
                            if hs and len(hs) <= _MAX_SCOPE_HASHES
                        }
                    else:
                        existing = self._scopes.get(table)
                        if existing:
                            for col in list(existing):
                                more = incoming.get(col)
                                if not more:
                                    # Unscoped write for this column widens the batch to table-wide.
                                    del existing[col]
                                else:
                                    existing[col].update(more)
                                    if len(existing[col]) > _MAX_SCOPE_HASHES:
                                        del existing[col]
            self._idle.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="djust-live-queries", daemon=True
                )
                self._thread.start()
            self._wake.set()

    def _after_fork(self) -> None:
        # A forked worker inherits the objects but not the thread, and possibly a held lock.
        global _process_token
        if self._pid:
            _process_token = uuid.uuid4().hex
            self._lock = threading.Lock()
            self._wake, self._idle = threading.Event(), threading.Event()
            self._idle.set()
            self._thread = None
            self._pending = {}
            self._scopes = {}
            self._batch_at = 0.0
        self._pid = os.getpid()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()  # keeps the channel layer's connections between batches
        try:
            while True:
                self._wake.wait()
                time.sleep(_BATCH_S)
                with self._lock:
                    self._wake.clear()
                    pending, self._pending = self._pending, {}
                    scopes, self._scopes = self._scopes, {}
                    batch_at, self._batch_at = self._batch_at, 0.0
                try:
                    self._hand_on(loop, pending, scopes, batch_at)
                except Exception as exc:  # noqa: BLE001 - one bad batch must not end the thread
                    from djust._internal.exposure.diagnostics import log_failure

                    log_failure(
                        logger, exc, "Live queries: a batch was lost (%s)", type(exc).__name__
                    )
                with self._lock:
                    if not self._pending:
                        self._idle.set()
        finally:
            loop.close()

    @staticmethod
    def _hand_on(
        loop: asyncio.AbstractEventLoop,
        pending: Dict[Optional[str], Any],
        scopes: Dict[str, Dict[str, Set[str]]],
        batch_at: float = 0.0,
    ) -> None:
        frozen_scopes: ScopeItems = tuple(
            (tbl, tuple(sorted((col, frozenset(hs)) for col, hs in col_map.items() if hs)))
            for tbl, col_map in sorted(scopes.items())
            if col_map
        )
        change = Change(
            frozenset(table for table in pending if table is not None),
            None in pending,
            tuple(
                (table, origin)
                for table, origin in pending.items()
                if table is not None and origin is not None
            ),
            False,
            frozen_scopes,
            batch_at or None,
        )
        deliver(change)
        layer = _shared_layer()
        if layer is not None:
            wire_scopes = {
                tbl: {col: sorted(hs) for col, hs in col_items}
                for tbl, col_items in frozen_scopes
                if col_items
            }
            message: Dict[str, Any] = {
                "type": "djust.live",
                "process": _process_token,
                "tables": sorted(change.tables),
                "unknown": change.unknown,
            }
            if wire_scopes:
                message["scopes"] = wire_scopes
            loop.run_until_complete(layer.group_send(GROUP, message))

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait until everything added so far has been handed on."""
        if self._thread is None or self._pid != os.getpid():
            return True
        return self._idle.wait(timeout)


_dispatcher = _Dispatcher()
#: A script or a task worker may exit right after its last write.
atexit.register(_dispatcher.flush)


def _shared_layer() -> Any:
    """The channel layer, if it reaches other processes."""
    from channels.layers import InMemoryChannelLayer, get_channel_layer

    layer = get_channel_layer()
    return None if layer is None or isinstance(layer, InMemoryChannelLayer) else layer


class _Listener:
    """This process's one member of :data:`GROUP`, on the loop that started it."""

    def __init__(self, layer: Any) -> None:
        self._layer = layer
        self.loop = asyncio.get_running_loop()
        self._task = self.loop.create_task(self._run())

    def alive(self) -> bool:
        return not self._task.done() and not self.loop.is_closed()

    async def _run(self) -> None:
        while True:
            renewal: Optional["asyncio.Task[None]"] = None
            try:
                # No prefix of our own: channels_redis has one receive lock per layer, and a
                # receiver waiting on another prefix starves every WebSocket of this process.
                channel = await self._layer.new_channel()
                await self._layer.group_add(GROUP, channel)
                renewal = self.loop.create_task(self._renew(channel))
                # Joining again after an outage: what was written meanwhile was sent to nobody.
                if _registered:
                    deliver(Change(frozenset(), unknown=True, missed=True))
                while True:
                    receive_message(await self._layer.receive(channel))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a layer outage must not end the listener
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "Live queries: channel layer failed (%s); retrying",
                    type(exc).__name__,
                    level="warning",
                )
                await asyncio.sleep(_RETRY_S)
            finally:
                if renewal is not None:
                    renewal.cancel()

    async def _renew(self, channel: str) -> None:
        while True:
            await asyncio.sleep(_RENEW_S)
            try:
                await self._layer.group_add(GROUP, channel)
            except Exception as exc:  # noqa: BLE001 - tried again in an hour, long before expiry
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "Live queries: renewing the group failed (%s)",
                    type(exc).__name__,
                    level="warning",
                )


_listener: Optional[_Listener] = None
_pg_bridge_started: Dict[int, FrozenSet[str]] = {}


def _ensure_listener() -> None:
    global _listener
    layer = _shared_layer()
    if layer is None:
        return
    with _registry_lock:
        if _listener is None or not _listener.alive():
            _listener = _Listener(layer)


def _ensure_pg_notify_bridge() -> None:
    """Start Postgres LISTEN on any channels configured via ``live_queries_pg_notify``."""
    channels = pg_notify_channels()
    if not channels:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    wanted = frozenset(channels)
    loop_key = id(loop)
    if _pg_bridge_started.get(loop_key) == wanted:
        return
    _pg_bridge_started[loop_key] = wanted

    async def _subscribe() -> None:
        from djust.db.exceptions import DatabaseNotificationNotSupported
        from djust.db.notifications import PostgresNotifyListener

        listener = PostgresNotifyListener.instance()
        for ch in sorted(wanted):
            try:
                await listener.ensure_listening(ch)
            except DatabaseNotificationNotSupported:
                logger.warning(
                    "Live queries Postgres NOTIFY bridge unavailable (PostgreSQL backend required)"
                )
                return
            except Exception as exc:  # noqa: BLE001
                from djust._internal.exposure.diagnostics import log_failure

                log_failure(
                    logger,
                    exc,
                    "Live queries Postgres NOTIFY bridge failed for %s (%s)",
                    ch,
                    type(exc).__name__,
                    level="warning",
                )

    loop.create_task(_subscribe())


def _parse_wire_scopes(raw: Any) -> ScopeItems:
    if not isinstance(raw, dict):
        return ()
    items: List[Tuple[str, Tuple[Tuple[str, FrozenSet[str]], ...]]] = []
    for tbl, col_map in sorted(raw.items()):
        if not isinstance(tbl, str) or not isinstance(col_map, dict):
            continue
        cols: List[Tuple[str, FrozenSet[str]]] = []
        for col, hs in sorted(col_map.items()):
            if not isinstance(col, str) or not isinstance(hs, (list, tuple)):
                continue
            clean = frozenset(h for h in hs if isinstance(h, str) and h)
            if clean:
                cols.append((col.lower(), clean))
        if cols:
            items.append((tbl.lower(), tuple(cols)))
    return tuple(items)


def receive_message(message: Any) -> None:
    """A batch from another process. Its content is not trusted: names and hashes are compared."""
    if not isinstance(message, dict) or message.get("process") == _process_token:
        return
    tables = message.get("tables")
    if not isinstance(tables, (list, tuple)):
        tables = ()
    deliver(
        Change(
            frozenset(table for table in tables if isinstance(table, str)),
            bool(message.get("unknown")),
            (),
            False,
            _parse_wire_scopes(message.get("scopes")),
        )
    )


def receive_pg_notify(channel: str, payload: Any) -> None:
    """Bridge a PostgreSQL ``LISTEN/NOTIFY`` payload into local live-query invalidation.

    Accepts JSON payloads carrying ``table`` / ``tables`` and optional ``scope`` / ``scopes``
    (or top-level scope columns), plain table-name strings (``{"raw": "shop_order"}``),
    or empty payloads on channels mapped to tables in ``DJUST_CONFIG["live_queries_pg_notify"]``.
    """
    if not enabled():
        return
    channels = pg_notify_channels()
    if channel not in channels:
        return
    default_tables = channels[channel]
    tables: Set[str] = set()
    raw_scope: Dict[str, Any] = {}

    if isinstance(payload, dict):
        if isinstance(payload.get("tables"), (list, tuple)):
            tables.update(t.lower() for t in payload["tables"] if isinstance(t, str) and t)
        elif isinstance(payload.get("table"), str) and payload["table"]:
            tables.add(payload["table"].lower())
        elif isinstance(payload.get("raw"), str):
            candidate = payload["raw"].strip()
            if _TABLE_IDENT_RE.match(candidate):
                tables.add(candidate.lower())
        if isinstance(payload.get("scope"), dict):
            raw_scope.update(payload["scope"])
        elif isinstance(payload.get("scopes"), dict):
            raw_scope.update(payload["scopes"])
        else:
            active_cols = _active_scope_columns()
            for col in active_cols:
                if col in payload:
                    raw_scope[col] = payload[col]
    elif isinstance(payload, str):
        candidate = payload.strip()
        if _TABLE_IDENT_RE.match(candidate):
            tables.add(candidate.lower())

    if not tables:
        tables.update(default_tables)

    if not tables:
        deliver(Change(frozenset(), unknown=True))
        return

    col_hashes: Dict[str, FrozenSet[str]] = {}
    for col, val in raw_scope.items():
        if isinstance(col, str) and col:
            hs = _hashes_for_values(col, val)
            if hs is not None:
                col_hashes[col.lower()] = hs
    # The database sends what it stores: see ``_converted_columns``.
    frozen_scopes = _freeze_scopes(
        {
            tbl: {c: hs for c, hs in col_hashes.items() if c not in _converted_columns(tbl)}
            for tbl in tables
        }
    )
    deliver(Change(frozenset(tables), False, (), False, frozen_scopes))


# ---------------------------------------------------------------------------
# 4. Matching
# ---------------------------------------------------------------------------

#: ``id(view) -> _Live``: the live views this process shows.
_registered: Dict[int, "_Live"] = {}
#: ``(time, change)`` of the last batches, oldest first.
_recent: Deque[Tuple[float, Change]] = collections.deque()
_recent_dropped = [float("-inf")]
_registry_lock = threading.RLock()


def deliver(change: Change) -> None:
    """Wake this process's live views that ``change`` concerns. Any thread."""
    from djust._internal.render import shared_render as _shared_render

    _shared_render.invalidate_tables(
        None if (change.unknown or change.missed) else change.tables,
        at=change.committed_at,
    )
    now = time.monotonic()
    with _registry_lock:
        _recent.append((now, change))
        while _recent and (len(_recent) > _RECENT_LIMIT or _recent[0][0] < now - _RECENT_S):
            _recent_dropped[0] = _recent.popleft()[0]
        entries = list(_registered.values())
    for entry in entries:
        entry.offer(change, now)


def _table_matches_scope(
    table: str,
    view_scopes: Dict[Optional[str], Dict[str, FrozenSet[str]]],
    change_scopes: Dict[str, Dict[str, FrozenSet[str]]],
) -> bool:
    """Whether a write to ``table`` with ``change_scopes`` matches ``view_scopes``."""
    req = view_scopes.get(table) or view_scopes.get(None)
    if not req:
        return True
    written_cols = change_scopes.get(table)
    if not written_cols:
        # Unscoped write (bulk/raw SQL): fail-closed and wake the view.
        return True
    for col, wanted_hashes in req.items():
        written_hashes = written_cols.get(col)
        if written_hashes is None:
            # This write did not carry a constraint for ``col``: fail-closed.
            continue
        if not (wanted_hashes & written_hashes):
            return False
    return True


def _matches(view: Any, change: Change) -> Optional[Tuple[Optional[List[str]]]]:
    """``None``: nothing to do. Otherwise a 1-tuple of the tables to read again, or of
    ``None`` for everything the view holds."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    wanted = live_tables(view)
    if wanted is None:
        return None
    named, tables = wanted
    written = change.tables
    if change.own:
        # What this view's own turn wrote alone, that turn has rendered.
        written = written - {
            table for table, origin in change.own if (origin() if origin else None) is view
        }
    if named:
        if change.missed:
            return (sorted(tables),) if tables else None
        hit = written & tables
        if not hit:
            return None
    else:
        if change.unknown:
            return (None,)
        if not written:
            return None
        reads, unknown = _held_rows.read_set(view, rows=False)
        if unknown:
            return (None,)
        hit = written & reads
        if not hit:
            return None

    if change.scopes and not change.missed:
        view_scopes = live_scopes(view)
        if view_scopes is not None:
            change_scopes = {tbl: dict(col_items) for tbl, col_items in change.scopes}
            matched = {t for t in hit if _table_matches_scope(t, view_scopes, change_scopes)}
            return (sorted(matched),) if matched else None
    return (sorted(hit),)


# ---------------------------------------------------------------------------
# 5. Refreshing
# ---------------------------------------------------------------------------

_slots: "weakref.WeakKeyDictionary[Any, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


class _Live:
    """One live view on the page of one connected client."""

    __slots__ = ("view", "target", "loop", "_tables", "_all", "_told", "_timer", "_next", "_task")

    def __init__(self, target: Any, view: Any) -> None:
        self.view = weakref.ref(view)
        self.target = weakref.ref(target)
        self.loop = asyncio.get_running_loop()
        # Written and read on ``loop`` only.
        self._tables: set = set()
        self._all = False
        #: When the last change it must show was handed on (``time.monotonic()``).
        self._told = 0.0
        self._timer: Any = None
        self._next = 0.0
        self._task: Any = None

    def current(self) -> Any:
        """The view, while its client still shows it."""
        view, target = self.view(), self.target()
        if view is None or target is None or _view_of(target) is not view:
            return None
        return view

    def offer(self, change: Change, at: float) -> None:
        """Any thread: wake the view if ``change``, handed on ``at``, concerns it."""
        view = self.view()
        if view is None or self.loop.is_closed():
            forget(self)
            return
        try:
            found = _matches(view, change)
        except Exception as exc:  # noqa: BLE001 - one view's bad ``live_queries`` must not stop the rest
            from djust._internal.exposure.diagnostics import log_failure_for

            log_failure_for(
                logger,
                (view,),
                exc,
                "Live queries: %s could not be matched (%s)",
                type(view).__name__,
                type(exc).__name__,
            )
            return
        if found is None:
            return
        try:
            self.loop.call_soon_threadsafe(self._schedule, found[0], at)
        except RuntimeError:  # the loop closed since
            forget(self)

    def _schedule(self, tables: Optional[List[str]], at: float) -> None:
        self._told = max(self._told, at)
        if tables is None:
            self._all = True
        else:
            self._tables.update(tables)
        if self._timer is None and self._task is None:
            self._timer = self.loop.call_at(max(self._next, self.loop.time()), self._start)

    def _start(self) -> None:
        self._timer = None
        self._task = self.loop.create_task(self._refresh())

    async def _refresh(self) -> None:
        try:
            slots = _slots.get(self.loop)
            if slots is None:
                slots = _slots[self.loop] = asyncio.Semaphore(_CONCURRENT_REFRESHES)
            async with slots:
                view, target = self.current(), self.target()
                if view is None:
                    forget(self)
                    return
                tables = None if self._all else sorted(self._tables)
                self._all, self._tables = False, set()
                self._next = self.loop.time() + _interval(view)
                await _push(target, tables, self._told)
        except Exception as exc:  # noqa: BLE001 - a background refresh has no caller to tell
            from djust._internal.exposure.diagnostics import log_failure

            log_failure(logger, exc, "Live queries: a refresh failed (%s)", type(exc).__name__)
        finally:
            self._task = None
            if (self._all or self._tables) and self._timer is None and not self.loop.is_closed():
                self._timer = self.loop.call_at(max(self._next, self.loop.time()), self._start)

    def cancel(self) -> None:
        """On ``loop``: drop a refresh that has not started. One that runs finishes."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._all, self._tables = False, set()


def _interval(view: Any) -> float:
    try:
        return max(0.0, float(getattr(view, "live_queries_interval", 0.5)))
    except (TypeError, ValueError):
        return 0.5


def _view_of(target: Any) -> Any:
    transport = getattr(target, "_transport", None)
    if transport is not None and callable(getattr(target, "deliver", None)):  # an SSE member
        return getattr(getattr(transport, "runtime", None), "view_instance", None)
    return getattr(target, "view_instance", None)


async def _push(target: Any, tables: Optional[List[str]], told: float) -> None:
    """One server-push turn on the client's own transport, for changes handed on by ``told``."""
    event = {
        "type": "server_push",
        "state": None,
        "handler": "_on_live_change",
        "payload": {"tables": tables},
        "group": None,
        "sender_channel": None,
    }
    from djust._internal.render import shared_render as _shared_render

    _shared_render.arrived(event, told)
    deliver_sse = getattr(target, "deliver", None)
    if callable(deliver_sse):
        await deliver_sse(event)
        return
    from channels.db import aclose_old_connections

    from djust.websocket import LiveViewConsumer

    await aclose_old_connections()  # Channels does this before each message it delivers
    push = getattr(type(target), "_server_push_to_view", LiveViewConsumer._server_push_to_view)
    await push(target, event)


def sync(target: Any, view: Any) -> None:
    """After a mount or a turn of ``view`` on ``target`` (a WebSocket consumer, a slot of
    one, or an SSE member), on its loop: register it if it is live, forget it if not."""
    from djust._internal.state import held_rows as _held_rows  # imports this module

    if view is None:
        return
    entry = _registered.get(id(view))
    if entry is not None and entry.view() is not view:
        entry = None
    if not enabled() or not live_nodes(view):
        if entry is not None:
            entry.cancel()
            forget(entry)
        return
    _register_view_scope_columns(view)
    if entry is not None and entry.target() is target:
        _ensure_pg_notify_bridge()
        return
    entry = _Live(target, view)
    with _registry_lock:
        _registered[id(view)] = entry
        missed = _missed_since(_held_rows.reading_since(view))
    _ensure_listener()
    _ensure_pg_notify_bridge()
    for at, change in missed:
        entry.offer(change, at)


def _missed_since(since: Optional[float]) -> List[Tuple[float, Change]]:
    """The batches delivered after ``since``, when the view may already have read."""
    if since is None or since <= _recent_dropped[0]:
        return (
            [(time.monotonic(), Change(frozenset(), unknown=True, missed=True))] if _recent else []
        )
    return [(at, change) for at, change in _recent if at >= since]


def forget(entry: _Live) -> None:
    """Stop refreshing ``entry``'s view."""
    with _registry_lock:
        for key, held in list(_registered.items()):
            if held is entry:
                del _registered[key]


def leave(target: Any) -> None:
    """``target`` disconnected or left its view."""
    with _registry_lock:
        entries = [entry for entry in _registered.values() if entry.target() is target]
    for entry in entries:
        entry.cancel()
        forget(entry)
