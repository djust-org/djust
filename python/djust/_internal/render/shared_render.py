"""Shared render: viewers who see the same page share one render of it.

A push or a data change refreshes every open copy of a page, and each copy runs
its queries and renders its template for itself, although a scoreboard is the
same for all of them. A view with ``shared_render = True`` is rendered once per
refresh and process: the first viewer renders, and the others diff that render
against the page their own browser shows. What they skip is
``get_context_data()``, its queries and the template. What each still does for
itself: the authorization of its turn, the hook that was pushed, its diff, its
frame and its saved state.

Setting it is the developer's statement that the page depends on the view's own
attributes and the database, and on nothing about the person. This module does
not take that on trust. A render is handed to another viewer only when

* the two views are in the same state: every attribute the views' code set is
  compared by value, with the URL, the tenant, the language, the time zone and
  the plain values their context processors supply (:func:`_state`);
* the whole page was rendered while nothing private was read (:class:`_Watch`):
  the request stands behind a recorder in the view's code and in the template,
  as do ``user``, ``perms`` and every other object a context processor supplies,
  and the output is searched for the request's CSRF token;
* the render began after the change that wakes the other viewer, and after that
  viewer's own last render, so nobody is shown older data than a render of their
  own would show.

Whatever cannot be decided is rendered per viewer, as without the option, and
the reason is logged once per class (:func:`_refuse`). Only server-originated
refreshes are shared; a user's own event always renders for that user.

A viewer who took a render keeps the page (the diff baseline) but not the values
behind it, so its next own render sends the renderer every value again.
"""

from __future__ import annotations

import collections
import datetime
import decimal
import enum
import logging
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, List, NamedTuple, Optional, Set, Tuple

logger = logging.getLogger(__name__)

#: Seconds a render stays available. A refresh reaches every viewer in well under this.
_TTL_S = 5.0
#: Seconds a class whose render read something private is rendered per viewer.
_SOLO_S = 600.0
#: Seconds a viewer waits for another's render before it makes its own.
_WAIT_S = 2.0
_KEYS_LIMIT = 256
_RENDERS_PER_KEY = 2

NEEDS_ATTR = "_djust_shared_needs"


class _Unshareable(Exception):
    """This view's render cannot be shared, and why."""


# ---------------------------------------------------------------------------
# What a refresh must show
# ---------------------------------------------------------------------------


def wants(view: Any) -> bool:
    """Whether ``view``'s class set ``shared_render = True``."""
    return getattr(type(view), "shared_render", False) is True


def has_shared_islands(view: Any) -> bool:
    """Whether ``view``'s class declares at least one ``@island(..., shared=True)``."""
    from djust.islands import declared

    return any(isl.shared for isl in declared(type(view)).values())


def wants_any(view: Any) -> bool:
    """Whether ``view`` uses whole-page ``shared_render`` or any shared island."""
    return wants(view) or has_shared_islands(view)


_TOLD = "djust_told"


class _Told:
    """Which push a message is, and when it reached this process.

    Equal to every other one: queued pushes coalesce by comparing their messages, and
    this is not part of what a push says.
    """

    __slots__ = ("share_id", "at")

    def __init__(self, share_id: Any, at: float) -> None:
        self.share_id = share_id if isinstance(share_id, str) else None
        self.at = at

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, _Told)

    __hash__ = None  # type: ignore[assignment]


def arrived(event: Any, at: Optional[float] = None) -> None:
    """Note when a server message reached this process (once per message)."""
    if isinstance(event, dict) and not isinstance(event.get(_TOLD), _Told):
        event[_TOLD] = _Told(event.pop("share_id", None), time.monotonic() if at is None else at)


def superseded(event: Any) -> None:
    """``event`` stands for an equal push that waited too: only a later render shows both."""
    told = event.get(_TOLD)
    if isinstance(told, _Told):
        event[_TOLD] = _Told(None, time.monotonic())


def expect(view: Any, events: Any) -> None:
    """The render that follows shows ``events``: until :func:`settle`, it may be shared."""
    if view is None or not wants_any(view):
        return
    needs = []
    for event in events:
        arrived(event)
        needs.append((event[_TOLD].share_id, event[_TOLD].at))
    view.__dict__[NEEDS_ATTR] = needs


def settle(view: Any) -> None:
    """The turn :func:`expect` announced is over."""
    if view is not None:
        getattr(view, "__dict__", {}).pop(NEEDS_ATTR, None)


def synced(view: Any) -> None:
    """``view`` is about to read what it renders."""
    view._djust_synced_at = time.monotonic()


# ---------------------------------------------------------------------------
# Noticing a private read
# ---------------------------------------------------------------------------


class _Watch:
    """What a watched render read that belongs to one person."""

    def __init__(self) -> None:
        self.read: Optional[str] = None

    def note(self, name: str) -> None:
        if self.read is None:
            self.read = name


#: What a render may ask the request without its answer being about the person: the
#: address, which is part of what two viewers must have in common.
_PUBLIC_REQUEST = frozenset(
    {
        "GET",
        "LANGUAGE_CODE",
        "__class__",
        "build_absolute_uri",
        "content_type",
        "encoding",
        "get_full_path",
        "get_full_path_info",
        "get_host",
        "get_port",
        "is_secure",
        "method",
        "path",
        "path_info",
        "resolver_match",
        "scheme",
    }
)
_watched_types: Dict[type, type] = {}


def _watched_request(request: Any, watch: _Watch) -> Any:
    """``request`` behind a recorder; still an instance of its own class."""
    kind = type(request)
    watched = _watched_types.get(kind)
    if watched is None:

        def read(self: Any, name: str) -> Any:
            real, watch = object.__getattribute__(self, "_djust_watched")
            if name == "_djust_watched":
                return real, watch
            if name not in _PUBLIC_REQUEST:
                watch.note("request.%s" % name)
            return getattr(real, name)

        def write(self: Any, name: str, value: Any) -> None:
            real, watch = object.__getattribute__(self, "_djust_watched")
            watch.note("request.%s" % name)
            setattr(real, name, value)

        watched = _watched_types[kind] = type(
            kind.__name__,
            (kind,),
            {"__getattribute__": read, "__setattr__": write, "__module__": kind.__module__},
        )
    proxy = object.__new__(watched)
    object.__setattr__(proxy, "_djust_watched", (request, watch))
    return proxy


def real_request(request: Any) -> Any:
    """The request itself, for the framework's own reads of a watched one."""
    if type(request) in _watched_types.values():
        return object.__getattribute__(request, "_djust_watched")[0]
    return request


def _delegate(operation: str) -> Callable[..., Any]:
    def call(self: Any, *args: Any) -> Any:
        value, watch, name = object.__getattribute__(self, "_djust_watched")
        watch.note(name)
        return getattr(value, operation)(*args)

    return call


def _watched_getattribute(self: Any, name: str) -> Any:
    value, watch, label = object.__getattribute__(self, "_djust_watched")
    watch.note(label)
    return getattr(value, name)


class _WatchedValue:
    """A value a context processor supplied: any use of it is noted, then answered."""

    __slots__ = ("_djust_watched",)

    __getattribute__ = _watched_getattribute


for _operation in (
    "__str__",
    "__repr__",
    "__format__",
    "__len__",
    "__iter__",
    "__contains__",
    "__getitem__",
    "__call__",
    "__eq__",
    "__ne__",
    "__lt__",
    "__le__",
    "__gt__",
    "__ge__",
    "__hash__",
    "__int__",
    "__float__",
    "__index__",
):
    setattr(_WatchedValue, _operation, _delegate(_operation))


def _watched_bool(self: Any) -> bool:
    value, watch, name = object.__getattribute__(self, "_djust_watched")
    watch.note(name)
    return bool(value)


setattr(_WatchedValue, "__bool__", _watched_bool)


def _watched_value(name: str, value: Any, watch: _Watch) -> Any:
    proxy = object.__new__(_WatchedValue)
    object.__setattr__(proxy, "_djust_watched", (value, watch, name))
    return proxy


def watch_sidecar(view: Any, sidecar: Dict[str, Any], names: Set[str]) -> None:
    """In a watched render, put the request-scoped objects the template can reach
    (``user``, ``perms``, ``messages``, ``request``, ...) behind the recorder."""
    watch = view.__dict__.get("_djust_shared_watch")
    if watch is None:
        return
    for name in names:
        if sidecar.get(name) is not None:
            sidecar[name] = _watched_value(name, sidecar[name], watch)


# ---------------------------------------------------------------------------
# Whether two views would render the same page
# ---------------------------------------------------------------------------

_PLAIN = frozenset(
    {
        str,
        int,
        float,
        bool,
        type(None),
        bytes,
        complex,
        decimal.Decimal,
        datetime.date,
        datetime.datetime,
        datetime.time,
        datetime.timedelta,
        uuid.UUID,
    }
)
_DEPTH_LIMIT = 24


def _content(value: Any, evaluated: bool = False, depth: int = 0) -> Any:
    """A hashable stand-in for ``value``, equal for two values that render alike.

    ``evaluated``: a QuerySet that holds rows stands for its query. Otherwise it is
    refused: which rows it read, and when, is not in the query.
    """
    kind = type(value)
    if kind in _PLAIN:
        return (kind, repr(value)) if kind is float else (kind, value)
    if depth > _DEPTH_LIMIT:
        raise _Unshareable("nested too deeply")
    if kind in (dict, list, tuple):
        from djust.change_detection import native_digest

        digest = native_digest(value) if depth == 0 else None
        if digest is not None:
            return kind, digest[0]
        if kind is dict:
            return kind, tuple(
                (_content(k, evaluated, depth + 1), _content(v, evaluated, depth + 1))
                for k, v in value.items()
            )
        return kind, tuple(_content(item, evaluated, depth + 1) for item in value)
    if kind in (set, frozenset):
        return kind, frozenset(_content(item, evaluated, depth + 1) for item in value)
    if isinstance(value, enum.Enum) or isinstance(value, type):
        return kind, value
    from django.db.models import Model, QuerySet
    from django.utils.functional import Promise
    from django.utils.safestring import SafeString

    if kind is SafeString:
        return kind, str(value)
    if isinstance(value, Promise):
        return Promise, str(value)
    if isinstance(value, Model) and issubclass(kind, Model):
        return (
            kind,
            value._state.db,
            # A relation it has loaded is shown as it was loaded. One this very render
            # loaded (``evaluated``) changes nothing.
            ()
            if evaluated
            else tuple(
                (name, _content(related, evaluated, depth + 1))
                for name, related in sorted(list(value._state.fields_cache.items()))
            ),
            tuple(
                (name, _content(held, evaluated, depth + 1))
                for name, held in list(value.__dict__.items())
                if name != "_state"
            ),
        )
    if isinstance(value, QuerySet) and issubclass(kind, QuerySet):
        if value._result_cache is not None and not evaluated:
            raise _Unshareable("rows that are already loaded")
        if value._prefetch_related_lookups:
            raise _Unshareable("a QuerySet with prefetch_related")
        try:
            sql, params = value.query.sql_with_params()
        except Exception:  # noqa: BLE001 - an empty query, or one that only runs
            raise _Unshareable("a QuerySet whose SQL is not known") from None
        return (
            kind,
            value.model,
            value.db,
            str(getattr(value._iterable_class, "__name__", "")),
            sql,
            _content(tuple(params), evaluated, depth + 1),
        )
    resolvers = sys.modules.get("djust.tenants.resolvers")
    if resolvers is not None and kind is resolvers.TenantInfo:
        # It equals another of the same id, but its other fields can be shown too.
        return kind, tuple(
            _content(getattr(value, name), evaluated, depth + 1) for name in kind.__slots__
        )
    raise _Unshareable("a %s" % kind.__name__)


#: Framework registries that must be empty: what they hold belongs to one connection.
_MUST_BE_EMPTY = {
    "_components": "it holds components",
    "_component_bindings": "it holds components",
    "_child_views": "it embeds other views",
    "_sticky_preserved": "it embeds other views",
    "_streams": "it uses streams",
    "_djust_activities": "it uses activities",
}


def _refuse_structure(view: Any) -> None:
    """Raise for a view whose page is more than its own template's output."""
    from djust._internal.render.static_render import is_static_render
    from djust.islands import declared
    from djust.renderers import HtmlRenderer

    if declared(type(view)):
        # An island's markup is kept from an earlier load, which nobody watched.
        raise _Unshareable("it has islands")
    held = view.__dict__
    for name, reason in _MUST_BE_EMPTY.items():
        if held.get(name):
            raise _Unshareable(reason)
    if getattr(view, "_upload_manager", None) is not None:
        raise _Unshareable("it accepts uploads")
    if getattr(view, "temporary_assigns", None):
        raise _Unshareable("it uses temporary_assigns")
    if is_static_render(view):
        raise _Unshareable("it sets static_render")
    renderer = held.get("_djust_renderer")
    if renderer is not None and not isinstance(renderer, HtmlRenderer):
        raise _Unshareable("it is not rendered as HTML")
    rust_view = held.get("_rust_view")
    if rust_view is None or rust_view.potential_authenticated_partial_root():
        raise _Unshareable("its page shell is rendered with it")
    if isinstance(getattr(type(view), "template", None), property):
        raise _Unshareable("its template is a property")


#: What the framework writes on a view as it renders. A name missing from here only makes two
#: views differ (they are rendered apart), never look alike.
_BOOKKEEPING = frozenset(
    {
        "_cached_csrf_token",
        "_current_html_size",
        "_framework_attrs",
        "_previous_html_size",
        "_sse_session",
    }
)


def _attributes(view: Any, rendered: bool = False) -> Dict[str, Any]:
    """The view's own attributes by content. ``rendered``: after its render, which may have
    filled its cached properties and QuerySets."""
    from djust._internal.state.held_rows import _cached_property_names
    from djust.change_detection import CHANGE_DETECTION_IGNORED

    cached = _cached_property_names(type(view)) if rendered else frozenset()

    framework: FrozenSet[str] = view.__dict__.get("_framework_attrs", frozenset())
    framework -= view.__dict__.get("_djust_set_before_init", frozenset())
    found: Dict[str, Any] = {}
    for name, value in list(view.__dict__.items()):
        if name in framework or name in CHANGE_DETECTION_IGNORED or name in _BOOKKEEPING:
            continue
        if name.startswith("_djust_"):
            continue
        if name == "head" and getattr(value, "__self__", None) is view:
            continue  # Django's ``View.setup()``: ``self.head = self.get``
        if name in cached:
            continue
        try:
            found[name] = _content(value, rendered)
        except _Unshareable as exc:
            raise _Unshareable("its attribute %s holds %s" % (name, exc)) from None
    return found


def _processor_values(view: Any, request: Any) -> Dict[str, Any]:
    """The plain values the context processors supply; objects are watched instead."""
    from djust.mixins.rust_bridge import _NO_FINGERPRINT, _request_scoped_fingerprint

    kept = view.__dict__.get("_context_processor_keys")
    try:
        supplied = view._apply_context_processors({}, request)
    finally:
        view._context_processor_keys = kept
    values = {}
    for name, value in supplied.items():
        if name == "csrf_token":
            continue  # looked for in the output
        keeps_out, fingerprint, _converted = _request_scoped_fingerprint(name, value)
        if keeps_out:
            continue
        if fingerprint is _NO_FINGERPRINT:
            try:
                fingerprint = _content(value)
            except _Unshareable as exc:
                raise _Unshareable("the context value %s is %s" % (name, exc)) from None
        values[name] = fingerprint
    return values


def _tenants(view: Any) -> Tuple[Any, ...]:
    """The view's tenant and the one that tenant-scoped managers filter by."""
    module = sys.modules.get("djust.tenants.middleware")
    current = module.get_current_tenant() if module is not None else None
    ids = []
    for tenant in (getattr(view, "_tenant", None), current):
        tenant_id = getattr(tenant, "id", None)
        if tenant is not None and tenant_id is None:
            raise _Unshareable("its tenant has no id")
        ids.append(None if tenant_id is None else str(tenant_id))
    return tuple(ids)


def _place(view: Any, request: Any) -> Tuple[Any, ...]:
    """What two viewers must share before their state is worth comparing."""
    from django.urls import get_script_prefix
    from django.utils import timezone, translation

    resolved: Any = getattr(request, "resolver_match", None)
    return (
        type(view),
        request.get_host(),
        request.scheme,
        get_script_prefix(),
        request.get_full_path(),
        repr(sorted(resolved.kwargs.items())) if resolved is not None else None,
        _tenants(view),
        translation.get_language(),
        timezone.get_current_timezone_name(),
    )


def _view_state(view: Any) -> Tuple[Any, ...]:
    """What the view holds: its attributes, its object and the arguments of its URL."""
    return (
        _attributes(view),
        _content(view.__dict__.get("_object")),
        _content(getattr(view, "args", None) or ()),
        _content(dict(getattr(view, "kwargs", None) or {})),
    )


def _state(view: Any, request: Any) -> Any:
    """Everything a render of ``view`` depends on but the database."""
    return (*_view_state(view), _processor_values(view, request))


# ---------------------------------------------------------------------------
# Renders on offer
# ---------------------------------------------------------------------------


class _Offer(NamedTuple):
    """One viewer's render, for the others."""

    began: float
    share_ids: FrozenSet[str]
    state: Any
    render: Any
    #: The tables the page's queries read (``None``: unknown).
    tables: Optional[FrozenSet[str]]


class _Slot:
    """The renders of one place, and the lock that lets one viewer make the next."""

    __slots__ = ("lock", "offers", "used")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.offers: List[_Offer] = []
        self.used = 0.0


_slots: "collections.OrderedDict[Any, _Slot]" = collections.OrderedDict()
_slots_lock = threading.Lock()
_solo_until: Dict[type, float] = {}
_said: Set[Tuple[type, str]] = set()


def _slot(place: Any) -> _Slot:
    now = time.monotonic()
    with _slots_lock:
        slot = _slots.pop(place, None) or _Slot()
        slot.used = now
        _slots[place] = slot
        while _slots:
            oldest, held = next(iter(_slots.items()))
            if held is slot or (len(_slots) <= _KEYS_LIMIT and held.used > now - _TTL_S):
                break
            del _slots[oldest]
        return slot


def _serves(offer: _Offer, needs: Any, view: Any, now: float) -> bool:
    """Whether ``offer`` shows everything ``view`` has been told of, or has shown."""
    if offer.began < now - _TTL_S or offer.began < getattr(view, "_djust_synced_at", 0.0):
        return False
    # The same push: that render began after it was sent. Another one: after it was received.
    return all(share_id in offer.share_ids or reached <= offer.began for share_id, reached in needs)


def _refuse(view: Any, reason: str, *, rest: bool = False) -> None:
    """Render ``view``'s class per viewer (``rest``: for a while), and say why, once."""
    cls = type(view)
    if rest:
        _solo_until[cls] = time.monotonic() + _SOLO_S
    if (cls, reason) not in _said:
        _said.add((cls, reason))
        logger.warning(
            "%s sets shared_render, but %s: it is rendered for each viewer instead.",
            cls.__name__,
            reason,
        )


def run(view: Any, render: Callable[[], Any]) -> Any:
    """``render()`` (a sync and a ``render_with_diff()``) or another viewer's, diffed for this one.

    Runs in the view's ``"render"`` step, so rows a write made stale are already dropped.
    """
    from djust.mixins.rust_bridge import full_html_requested

    needs = view.__dict__.pop(NEEDS_ATTR, None)
    if (
        needs is None
        or full_html_requested(view)
        or _solo_until.get(type(view), 0.0) > time.monotonic()
    ):
        return render()
    request = getattr(view, "request", None)
    if request is None:
        return render()
    try:
        _refuse_structure(view)
        place = _place(view, request)
        state = _state(view, request)
    except _Unshareable as exc:
        _refuse(view, str(exc))
        return render()
    slot = _slot(place)
    if not slot.lock.acquire(timeout=_WAIT_S):
        return render()
    try:
        now = time.monotonic()
        for offer in slot.offers:
            if offer.state == state and _serves(offer, needs, view, now):
                return _take(view, offer)
        offer_made, result = _lead(view, request, state, needs, render)
        if offer_made is not None:
            slot.offers = [offer_made, *slot.offers][:_RENDERS_PER_KEY]
        return result
    finally:
        slot.lock.release()


def render_shared(view: Any) -> Any:
    """A sync and a ``render_with_diff()`` of ``view``, or another viewer's (:func:`run`)."""
    from djust.sync_turn import run_sync_step

    def sync_and_render() -> Any:
        view._sync_state_to_rust()
        return view.render_with_diff()

    return run_sync_step(view, "render", run, view, sync_and_render)


def _take(view: Any, offer: _Offer) -> Any:
    """Diff another viewer's render against ``view``'s page."""
    from djust._internal.state.held_rows import note_reads

    view._rust_view.supply_render(offer.render)
    view._sync_done_this_cycle = True  # nothing to sync: the render is made
    _forget_context(view)
    view._changed_keys = None
    view._djust_synced_at = offer.began
    note_reads(view, offer.tables)
    return view.render_with_diff()


def _forget_context(view: Any) -> None:
    """The renderer's copy of the context is not what the page shows: send all of it next time."""
    view._prev_context_refs = {}
    view._prev_context_fingerprints = {}
    if getattr(view, "_static_assigns_sent", False):
        view._static_assigns_sent = False


def _effects(view: Any) -> Tuple[int, int]:
    return (
        len(view.__dict__.get("_outbound") or ()),
        len(view.__dict__.get("_deferred_callbacks") or ()),
    )


def _lead(
    view: Any, request: Any, state: Any, needs: Any, render: Callable[[], Any]
) -> Tuple[Optional[_Offer], Any]:
    """Render ``view`` under watch; the offer is ``None`` when it may not be shared."""
    from djust._internal.render.background_render import _discard_baseline
    from djust._internal.state.held_rows import read_set

    rust_view = view._rust_view
    if view.__dict__.get("_djust_shared_clean") != rust_view.baseline_epoch():
        # Some of what it would reuse was rendered unwatched: render every node.
        rust_view.forget_fragments()
        _forget_context(view)
    before = _attributes(view, rendered=True)
    began = time.monotonic()
    effects = _effects(view)
    watch = _Watch()
    view.__dict__["_djust_shared_watch"] = watch
    view.request = _watched_request(request, watch)
    result = None
    try:
        result = render()
    except Exception:  # noqa: BLE001 - rendered again below, where its error counts
        watch.note("something a shared render cannot supply")
    finally:
        view.request = request
        view.__dict__.pop("_djust_shared_watch", None)
    if watch.read is not None:
        # A stand-in answered in place of the real object. That is good enough to
        # notice, not to show: render it again, whole.
        _refuse(view, "its render reads %s" % watch.read, rest=True)
        _discard_baseline(view)
        view._sync_done_this_cycle = False
        return None, render()
    reason = _changed(view, before, effects)
    if reason is not None:
        _refuse(view, reason, rest=True)
        return None, result
    offered = rust_view.shared_render()
    if offered is None:
        return None, result
    if _shows_csrf_token(offered.html, request):
        _refuse(view, "its page holds a CSRF token", rest=True)
        return None, result
    view.__dict__["_djust_shared_clean"] = rust_view.baseline_epoch()
    tables, unknown = read_set(view, rows=False)
    share_ids = frozenset(share_id for share_id, _reached in needs if share_id is not None)
    return _Offer(began, share_ids, state, offered, None if unknown else tables), result


def _changed(view: Any, before: Dict[str, Any], effects: Any) -> Optional[str]:
    """What the render did besides rendering, which a viewer who takes it would miss."""
    if _effects(view) != effects:
        return "its render sends something to the page"
    try:
        if _attributes(view, rendered=True) == before:
            return None
    except _Unshareable:
        pass  # An attribute that cannot be compared counts as changed.
    return "get_context_data() changes the view"


def _shows_csrf_token(html: str, request: Any) -> bool:
    from djust._internal.render.render_digest import _CSRF_TOKEN, _csrf_secret, _unmask

    secret = _csrf_secret(request)
    return secret is not None and any(
        _unmask(found.group(0)) == secret for found in _CSRF_TOKEN.finditer(html)
    )


# ---------------------------------------------------------------------------
# Shared islands (@island(..., shared=True))
# ---------------------------------------------------------------------------

_ISLAND_RENDERS_PER_KEY = 4
#: Where the view keeps ``page_title`` and ``page_meta``.
_ISLAND_PAGE_VALUES = frozenset({"_page_title", "_page_meta"})
#: On a view while it renders an island for others: the :class:`_Watch` of that render.
ISLAND_WATCH_ATTR = "_djust_shared_island_watch"


class _IslandOffer(NamedTuple):
    """One viewer's rendered island markup, for other viewers in the same state."""

    began: float
    share_ids: FrozenSet[str]
    state: Any
    html: Any
    tables: Optional[FrozenSet[str]]


class _IslandSlot:
    """The cached renders for one island place and the lock serializing the lead render."""

    __slots__ = ("lock", "offers", "used")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.offers: List[_IslandOffer] = []
        self.used = 0.0


_island_slots: "collections.OrderedDict[Any, _IslandSlot]" = collections.OrderedDict()
_island_slots_lock = threading.Lock()
_island_solo_until: Dict[Tuple[type, str], float] = {}
_island_said: Set[Tuple[type, str, str]] = set()
#: Per-table last write timestamps so shared island offers invalidate immediately on writes.
_table_written_at: Dict[str, float] = {}
_unknown_written_at: float = 0.0
_written_lock = threading.Lock()


def has_island_offers() -> bool:
    """Fast check for ``_held_rows._recorder``: True only when shared islands are cached."""
    return bool(_island_slots)


def invalidate_tables(tables: Optional[FrozenSet[str]], *, at: Optional[float] = None) -> None:
    """Mark ``tables`` (or all tables when ``None``) written at ``at`` so older island offers expire."""
    global _unknown_written_at
    stamp = time.monotonic() if at is None else at
    with _written_lock:
        if tables is None:
            _unknown_written_at = max(_unknown_written_at, stamp)
        else:
            for table in tables:
                prev = _table_written_at.get(table, 0.0)
                if stamp > prev:
                    _table_written_at[table] = stamp


def note_write(connection: Any, tables: Optional[FrozenSet[str]]) -> None:
    """Invalidate shared island offers for ``tables`` once ``connection`` commits."""
    try:
        if not connection.in_atomic_block and connection.get_autocommit():
            invalidate_tables(tables)
            return
        hooks = connection.run_on_commit
        noted = getattr(connection, "_djust_shared_noted", None)
        if noted is None or noted[0] is not hooks:
            noted = connection._djust_shared_noted = (hooks, set())
        key = (tables, tuple(connection.savepoint_ids))
        if key in noted[1]:
            return
        noted[1].add(key)
        connection.on_commit(lambda: invalidate_tables(tables), robust=True)
    except Exception:  # noqa: BLE001
        invalidate_tables(tables)


def _in_atomic_block() -> bool:
    """True when any initialized DB connection is inside an uncommitted atomic block."""
    from django.db import connections

    return any(
        getattr(conn, "in_atomic_block", False) for conn in connections.all(initialized_only=True)
    )


def _island_slot(place: Any) -> _IslandSlot:
    now = time.monotonic()
    with _island_slots_lock:
        slot = _island_slots.pop(place, None) or _IslandSlot()
        slot.used = now
        _island_slots[place] = slot
        while _island_slots:
            oldest, held = next(iter(_island_slots.items()))
            if held is slot or (len(_island_slots) <= _KEYS_LIMIT and held.used > now - _TTL_S):
                break
            del _island_slots[oldest]
        return slot


def _refuse_island(bound: Any, reason: str, *, rest: bool = False) -> None:
    """Render this island per viewer (``rest``: for a while), and log why once."""
    cls = type(bound._view)
    key = (cls, bound.name)
    if rest:
        _island_solo_until[key] = time.monotonic() + _SOLO_S
    if (cls, bound.name, reason) not in _island_said:
        _island_said.add((cls, bound.name, reason))
        logger.warning(
            "%s.%s sets shared=True, but %s: it is rendered for each viewer instead.",
            cls.__name__,
            bound.name,
            reason,
        )


def _island_place(bound: Any, request: Any) -> Tuple[Any, ...]:
    """What two viewers must share before their island inputs are compared."""
    from django.urls import get_script_prefix
    from django.utils import timezone, translation

    view = bound._view
    # The address is always part of it: a loader can reach it (``self.kwargs``, a helper
    # function given the view) without naming it where djust would look.
    place = (
        _place(view, request)
        if request is not None
        else (
            type(view),
            get_script_prefix(),
            _tenants(view),
            translation.get_language(),
            timezone.get_current_timezone_name(),
        )
    )
    return (bound.name, bound.declaration.template_name, *place)


def _island_state(bound: Any) -> Any:
    """Everything the island can read off its view, by content.

    Every attribute counts, not only those the loader names. What a loader reads through a
    helper function, ``getattr`` or ``self.kwargs`` cannot be found in its code, and an input
    that is overlooked here shows one viewer the data of another.
    """
    from djust.change_detection import CHANGE_DETECTION_IGNORED

    view = bound._view
    state = _view_state(view)
    # View options that change detection passes over (``page_slug``, ``login_url``, ...) and
    # the page's title and meta tags are still values that a loader can read.
    passed_over = []
    for name, value in sorted(list(view.__dict__.items())):
        if name in _ISLAND_PAGE_VALUES or (
            name in CHANGE_DETECTION_IGNORED
            and not name.startswith("_")
            and name not in ("request", "args", "kwargs")  # watched, or in ``state``
        ):
            try:
                passed_over.append((name, _content(value)))
            except _Unshareable as exc:
                raise _Unshareable("its attribute %s holds %s" % (name, exc)) from None
    return (*state, tuple(passed_over))


def _island_serves(
    offer: _IslandOffer,
    needs: Any,
    bound: Any,
    now: float,
    explicit_at: float,
) -> bool:
    """Whether ``offer`` is fresh for ``bound``'s viewer right now."""
    if offer.began < now - _TTL_S:
        return False
    if offer.tables is None:
        return False
    with _written_lock:
        if _unknown_written_at >= offer.began:
            return False
        for table in offer.tables:
            if _table_written_at.get(table, 0.0) >= offer.began:
                return False
    if explicit_at and offer.began < explicit_at:
        return False
    loaded_at = getattr(bound, "_loaded_at", 0.0)
    if loaded_at and offer.began <= loaded_at:
        return False
    if needs:
        return all(
            share_id in offer.share_ids or reached <= offer.began for share_id, reached in needs
        )
    return True


def _lead_island(
    bound: Any,
    request: Any,
    state: Any,
    needs: Any,
    call: Callable[[], Any],
) -> Tuple[Optional[_IslandOffer], Any]:
    """Run ``bound``'s loader + template render under watch; return ``(offer_or_none, html)``."""
    from djust._internal.state.held_rows import _view_reads

    view = bound._view
    before = _attributes(view, rendered=True)
    effects = _effects(view)
    began = time.monotonic()
    watch = _Watch()
    had_request = request is not None
    if had_request:
        view.request = _watched_request(request, watch)
    view.__dict__[ISLAND_WATCH_ATTR] = watch
    raised: Optional[Exception] = None
    html = None
    try:
        html = call()
    except Exception as exc:  # noqa: BLE001 - raised again below, unless a stand-in caused it
        raised = exc
    finally:
        view.__dict__.pop(ISLAND_WATCH_ATTR, None)
        if had_request:
            view.request = request
    if watch.read is not None:
        # The island touched private request state (user/session/cookies/headers):
        # refuse sharing, put this island in solo cooldown, and re-run with the real request.
        _refuse_island(bound, "its render reads %s" % watch.read, rest=True)
        html = call()
        bound._loaded_at = time.monotonic()
        return None, html
    if raised is not None:
        raise raised
    if _changed(view, before, effects) is not None:
        _refuse_island(bound, "its loader changes the view", rest=True)
        bound._loaded_at = began
        return None, html
    if request is not None and _shows_csrf_token(str(html), request):
        _refuse_island(bound, "its markup holds a CSRF token", rest=True)
        bound._loaded_at = began
        return None, html
    bound._loaded_at = began
    if _in_atomic_block():
        return None, html
    tables, unknown, _known, _token = _view_reads(bound)
    if unknown:
        return None, html
    share_ids = frozenset(sid for sid, _r in (needs or ()) if sid is not None)
    return _IslandOffer(began, share_ids, state, html, tables), html


def run_island(bound: Any, call: Callable[[], Any], *, explicit_at: float = 0.0) -> Any:
    """Run ``bound``'s render or reuse another viewer's fresh :class:`_IslandOffer`."""
    from djust._internal.state.held_rows import note_reads, reading

    view = bound._view
    solo_key = (type(view), bound.name)
    if _island_solo_until.get(solo_key, 0.0) > time.monotonic():
        html = call()
        bound._loaded_at = time.monotonic()
        return html
    request = real_request(getattr(view, "request", None))
    try:
        place = _island_place(bound, request)
        state = _island_state(bound)
    except _Unshareable as exc:
        _refuse_island(bound, str(exc))
        html = call()
        bound._loaded_at = time.monotonic()
        return html
    needs = view.__dict__.get(NEEDS_ATTR)
    slot = _island_slot(place)
    if not slot.lock.acquire(timeout=_WAIT_S):
        html = call()
        bound._loaded_at = time.monotonic()
        return html
    try:
        now = time.monotonic()
        for offer in slot.offers:
            if offer.state == state and _island_serves(offer, needs, bound, now, explicit_at):
                with reading(bound):
                    note_reads(bound, offer.tables, rendered=True)
                bound._loaded_at = offer.began
                return offer.html
        offer_made, html = _lead_island(bound, request, state, needs, call)
        if offer_made is not None:
            slot.offers = [offer_made, *slot.offers][:_ISLAND_RENDERS_PER_KEY]
        return html
    finally:
        slot.lock.release()


def reset_island_cache_for_tests() -> None:
    """Clear shared island offers, solo cooldowns, and write timestamps (test-only)."""
    global _unknown_written_at
    with _island_slots_lock:
        _island_slots.clear()
    _island_solo_until.clear()
    _island_said.clear()
    with _written_lock:
        _table_written_at.clear()
        _unknown_written_at = 0.0
