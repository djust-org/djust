"""``@cache``: the result of a handler is kept on the server (#4501).

A repeated call within the TTL does not run the handler. The state the handler
left behind the first time is put back on the view, and the turn goes on as
usual: it renders, diffs against what the client shows now, and sends the
patches. The page is therefore always the one the view's state describes. Until
2.0.0rc10 the browser kept the PATCHES of the first answer and applied them
again; patches are a difference from one page, and are wrong on any other.

The entries belong to one mounted view: nothing is shared between users, tabs
or sessions. They go when the view does, and when a step of the view writes to
the database (:func:`forget`, called by :mod:`djust._internal.state.held_rows`). The HTTP
fallback builds the view for each request, so there every call runs.

What an entry holds: the attributes the handler assigned or changed, and a
snapshot of all the others. It answers a call only while the others still
compare equal, so a handler that also reads ``self.category`` runs again after
the category changed, although only its parameters are in the key. An
attribute the handler adds to (``self.runs += 1``) is neither. Containers
are copied when kept and when put back; every other object (a model, a
QuerySet with its fetched rows) is kept as it is.

A call is not kept when putting back attributes would not repeat it: it raised,
wrote to the database or the session, queued an effect (a push event, a
redirect, a flash message), scheduled background work, changed a stream or a
component, asked for a certain kind of render, or left a value too large to
compare.
"""

from __future__ import annotations

import dis
import functools
import inspect
import logging
import time
import types
from collections import OrderedDict
from typing import Any, Callable, Dict, FrozenSet, Hashable, NamedTuple, Optional, Tuple

from djust._internal.state.state import StateProperty
from djust.change_detection import CHANGE_DETECTION_IGNORED, deep_fingerprint

logger = logging.getLogger(__name__)

#: The view attribute holding the entries (in ``CHANGE_DETECTION_IGNORED``).
CACHE_ATTR = "_djust_handler_results"
#: Entries kept per view; the one used longest ago goes first.
MAX_ENTRIES = 50

#: The framework's own notes on a view, first assigned after ``__init__``, so
#: ``_framework_attrs`` does not hold them. With every ``_djust_*`` name, they
#: say nothing about the application's state.
_BOOKKEEPING: FrozenSet[str] = frozenset(
    {"_reactive_state", "_previous_html_size", "_current_html_size"}
)
_GONE = object()

_now = time.monotonic


class _Uncopyable(Exception):
    """The value cannot be put back later (a component, a cycle)."""


class _Entry(NamedTuple):
    expires: float
    #: The attributes the handler wrote, with copies of their values.
    written: Dict[str, Any]
    #: The snapshot of every other attribute.
    others: Dict[str, Any]
    #: The attributes the handler adds to (:func:`_added_to`): left alone.
    added_to: FrozenSet[str]


class _Before(NamedTuple):
    snapshot: Dict[str, Any]
    #: The objects themselves: held, so an ``id()`` cannot be reused.
    objects: Dict[str, Any]
    session_modified: bool
    #: The attributes of the view's components, which hold state of their own.
    components: Dict[Any, Dict[str, Any]]


def forget(view: Any) -> None:
    """Drop every kept result of ``view``."""
    getattr(view, "__dict__", {}).pop(CACHE_ATTR, None)


def cached(view: Any, handler: Callable[..., Any], args: Any, kwargs: Any) -> Callable[..., Any]:
    """``handler``, answered from the kept results when it declares ``@cache``.

    The answer is a method bound to ``view`` like the handler, so the caller's
    attribution of statements and spans (``__self__``) is unchanged.
    """
    config = (getattr(handler, "_djust_decorators", None) or {}).get("cache")
    if not config or getattr(handler, "__self__", None) is not view:
        return handler
    key = _key(handler, config.get("key_params") or (), args, kwargs or {})
    if key is None:
        return handler
    ttl = config.get("ttl", 60)

    if inspect.iscoroutinefunction(handler):

        @functools.wraps(handler)
        async def acall(owner: Any, *a: Any, **kw: Any) -> Any:
            before = _before(owner)
            if _put_back(owner, key, before):
                return None
            result = await handler(*a, **kw)
            _keep(owner, key, ttl, before, _added_to(type(owner), handler))
            return result

        return types.MethodType(acall, view)

    @functools.wraps(handler)
    def call(owner: Any, *a: Any, **kw: Any) -> Any:
        before = _before(owner)
        if _put_back(owner, key, before):
            return None
        result = handler(*a, **kw)
        _keep(owner, key, ttl, before, _added_to(type(owner), handler))
        return result

    return types.MethodType(call, view)


def _key(handler: Any, key_params: Any, args: Any, kwargs: Dict[str, Any]) -> Optional[Hashable]:
    """The handler's name and the parameters that tell two calls apart: those
    ``key_params`` names, or all of them when it names none that is there."""
    try:
        bound = inspect.signature(handler).bind(*args, **kwargs)
    except (TypeError, ValueError):
        return None  # the call itself reports it
    bound.apply_defaults()
    params: Dict[str, Any] = {}
    for name, value in bound.arguments.items():
        if bound.signature.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
            params.update(value)
        else:
            params[name] = value
    chosen = {name: params[name] for name in key_params if name in params} or params
    fingerprint, truncated = deep_fingerprint(chosen)
    return None if truncated else (handler.__name__, fingerprint)


def _snapshot(view: Any) -> Dict[str, Any]:
    from djust.websocket import _snapshot_assigns

    snapshot = _snapshot_assigns(view)
    return {name: value for name, value in snapshot.items() if not _is_bookkeeping(name)}


def _is_bookkeeping(name: str) -> bool:
    return name in _BOOKKEEPING or name.startswith("_djust_")


def _session_modified(view: Any) -> bool:
    session = getattr(view.__dict__.get("request"), "session", None)
    return bool(getattr(session, "modified", False))


def _before(view: Any) -> _Before:
    return _Before(
        _snapshot(view), view.__dict__.copy(), _session_modified(view), _components(view)
    )


def _components(view: Any) -> Dict[Any, Dict[str, Any]]:
    components = view.__dict__.get("_components") or {}
    return {name: dict(getattr(c, "__dict__", {})) for name, c in components.items()}


def _same_objects(one: Dict[Any, Any], other: Dict[Any, Any]) -> bool:
    return one.keys() == other.keys() and all(one[name] is other[name] for name in one)


def _put_back(view: Any, key: Hashable, before: _Before) -> bool:
    """Answer the call from its entry, if there is one that still holds."""
    entries = view.__dict__.get(CACHE_ATTR)
    entry: Optional[_Entry] = entries.get(key) if entries else None
    if entry is None:
        return False
    if entry.expires <= _now():
        return False  # stays for its attribute names: see _keep()
    others = {
        name: v
        for name, v in before.snapshot.items()
        if name not in entry.written and name not in entry.added_to
    }
    if others != entry.others:
        return False
    for name, value in entry.written.items():
        if value is _GONE:
            view.__dict__.pop(name, None)
        else:
            view.__dict__[name] = _copy(value)
    entries.move_to_end(key)
    logger.debug("[djust] @cache: %s.%s answered from its result", type(view).__name__, key[0])  # type: ignore[index]
    return True


def _keep(view: Any, key: Hashable, ttl: float, before: _Before, added_to: FrozenSet[str]) -> None:
    after = view.__dict__
    entries = after.get(CACHE_ATTR)
    earlier: Optional[_Entry] = entries.pop(key, None) if entries else None
    if _had_an_effect(view, before):
        return
    snapshot = _snapshot(view)
    if any(_too_large(entry) for entry in snapshot.values()):
        return
    names = {
        name
        for name in set(snapshot) | set(before.snapshot)
        if before.objects.get(name, _GONE) is not after.get(name, _GONE)
        or before.snapshot.get(name, _GONE) != snapshot.get(name, _GONE)
    }
    if earlier is not None:
        # An assignment of the value that was already there cannot be seen. The
        # same call wrote these before.
        names.update(earlier.written)
    names -= added_to
    try:
        written = {name: _copy(after.get(name, _GONE)) for name in names if _storable(view, name)}
    except _Uncopyable:
        return
    others = {name: value for name, value in snapshot.items() if name not in names | added_to}
    if entries is None or CACHE_ATTR not in after:
        entries = after[CACHE_ATTR] = OrderedDict()
    entries[key] = _Entry(_now() + ttl, written, others, added_to)
    while len(entries) > MAX_ENTRIES:
        entries.popitem(last=False)


def _storable(view: Any, name: str) -> bool:
    if name == "_streams" or name in getattr(view, "_component_bindings", {}):
        raise _Uncopyable(name)
    return True


@functools.lru_cache(maxsize=1024)
def _augmented(function: Any) -> FrozenSet[str]:
    """The attributes ``function`` only ever assigns with ``+=`` and its kind."""
    code = getattr(inspect.unwrap(function), "__code__", None)
    if code is None:
        return frozenset()
    added, assigned = set(), set()
    in_place = False
    for step in dis.get_instructions(code):
        if step.opname == "STORE_ATTR":
            (added if in_place else assigned).add(step.argval)
            in_place = False
        elif step.opname == "BINARY_OP":
            in_place = step.argrepr.endswith("=")
        elif step.opname not in ("SWAP", "CACHE"):
            in_place = False
    return frozenset(added - assigned)


def _added_to(view_class: type, handler: Any) -> FrozenSet[str]:
    """The storage names of the attributes the handler adds to.

    ``self.runs += 1`` depends on the value that was there, so putting an old
    result back would count backwards. A repeated call leaves them as they are:
    the handler did not run. Seen in the handler's own code only.
    """
    names = _augmented(getattr(handler, "__func__", handler))
    fields = (inspect.getattr_static(view_class, name, None) for name in names)
    return names | {
        field.attr_name for field in fields if isinstance(field, StateProperty) and field.attr_name
    }


def _too_large(entry: Any) -> bool:
    """A container ``_snapshot_assigns`` gave up walking: it never compares equal."""
    return type(entry) is tuple and len(entry) == 3 and type(entry[2]) is object


def _had_an_effect(view: Any, before: _Before) -> bool:
    """Whether the call did something that putting back attributes would not."""
    from djust._internal.state.held_rows import is_marked

    state = view.__dict__
    if is_marked(view) or state.get("_async_tasks"):
        return True
    pending = getattr(view, "_has_pending", None)
    if callable(pending) and pending():
        return True
    if _session_modified(view) and not before.session_modified:
        return True
    components = _components(view)
    if components.keys() != before.components.keys() or not all(
        _same_objects(components[name], before.components[name]) for name in components
    ):
        return True
    framework = getattr(view, "_framework_attrs", frozenset()) | CHANGE_DETECTION_IGNORED
    return any(
        before.objects.get(name, _GONE) is not state.get(name, _GONE)
        for name in framework
        if not _is_bookkeeping(name)
    )


def _copy(value: Any, path: Tuple[int, ...] = ()) -> Any:
    """``value`` with its plain containers copied, at any depth."""
    kind = type(value)
    if kind in (list, dict, tuple, set):
        if id(value) in path or len(path) > 32:
            raise _Uncopyable
        path = (*path, id(value))
        if kind is dict:
            return {name: _copy(item, path) for name, item in value.items()}
        if kind is set:
            return set(value)
        return kind([_copy(item, path) for item in value])
    if _is_component(value) or isinstance(value, (list, dict, set)):
        # A subclass of a container may keep more than its items.
        raise _Uncopyable
    return value


def _is_component(value: Any) -> bool:
    from djust.components.base import BoundComponent, Component, LiveComponent

    return isinstance(value, (BoundComponent, Component, LiveComponent))
