"""Sidecar model/QuerySet/object floor proxies for template rendering (#4530)."""

from __future__ import annotations

import inspect
from datetime import date, datetime, time, timedelta
from datetime import timezone as _dt_timezone
from datetime import tzinfo as _dt_tzinfo
from decimal import Decimal
from types import ModuleType as _ModuleType
from typing import Any, Callable, Dict, Optional, cast
from uuid import UUID

from django.db import models
from django.utils.datastructures import MultiValueDict
from django.utils.safestring import SafeData

from djust._mapping import mapping_items

from djust._internal.state.json_encoder import (
    DjangoJSONEncoder,
    _field_type_excluded_for,
    _model_class_of,
    logger,
)

# ---------------------------------------------------------------------------
# Direct Python-to-Python value normalizer (replaces json.loads(json.dumps()))
# ---------------------------------------------------------------------------

# Singleton encoder instance reused for model serialization (GIL-safe: only
# calls _serialize_model_safely which mutates _property_cache and
# obj._djust_prop_cache -- dict writes are atomic under CPython's GIL but
# this is not truly thread-safe under free-threaded builds).
_encoder = DjangoJSONEncoder()


#: Values a dotted lookup has no reason to reach through the raw-Python
#: sidecar. ``None`` carries nothing; the scalars are the shapes djust's own
#: value stack already owns end to end (``Context::get`` for the value itself,
#: ``string_index`` for Django's step-3 index over a ``str``). Keeping them out
#: confines the sidecar to the objects #2501 is about and leaves every scalar
#: cell rendering exactly what it renders today (#1079).
#:
#: Containers are deliberately NOT here, unlike the LiveView-path builder in
#: ``mixins/rust_bridge.py``: the objects this sidecar exists for routinely
#: arrive inside a list or a dict (``{{ rows.0.cls_attr }}``,
#: ``{{ d.x.cls_attr }}``), and the walk reaches them through its own
#: item-access and integer-index arms.
#:
#: Admitting a container is NOT free, and an earlier version of this comment
#: claimed it was (#2508 review). The lookup WALK is lazy — no property getter
#: or nullary method is evaluated until a template names it, which is the
#: design's load-bearing constraint — but the floor ADMISSION eagerly
#: traverses and rebuilds every admitted container once per render, whether or
#: not the template touches it. Measured: ~1 ms for a list of 1000 dicts, ~5 ms
#: for 5000. That is the price of the floor holding transitively; it is worth
#: knowing rather than mis-stating.
_SIDECAR_SKIP_TYPES = (bool, int, float, str, bytes)


def build_render_sidecar(context: Dict[str, Any]) -> Dict[str, Any]:
    """Build the raw-Python sidecar for a standalone template render (#2501).

    ``Context::resolve``'s sidecar walk is the ONE implementation of Django's
    ``Variable._resolve_lookup`` in this codebase — mapping item access,
    ``getattr`` (which is what reaches a class attribute, a property or a
    descriptor), the auto-call with its ``do_not_call_in_templates`` /
    ``alters_data`` guards, then the integer index. Until #2501 only the
    LiveView path attached it, so the same ``{{ obj.cls_attr }}`` resolved
    there and rendered empty through ``render_template`` /
    ``render_template_with_dirs`` / ``DjustTemplateBackend``.

    Called from Rust at those entry points with the render context, so the
    caller does not have to know the sidecar exists — the three paths get it
    from the dict they already pass.

    Every value is routed through :func:`_protect_sidecar_tree` here, at the
    point of entry, rather than left to the walk. The walk protects what IT
    resolves, but the sidecar has a second sink: the custom-tag bridge
    (``djust_templates::registry``, three injection sites) sets these objects
    straight into the Python context a ``{% tag %}`` handler receives,
    OVERWRITING the serialized entry. That sink never touches the walk, so a
    build-time pass is the only thing standing between a handler and a raw
    model.

    **The pass descends into containers**, and that is not an embellishment —
    it is the difference between a floor and a decoration. This builder
    deliberately admits ``list`` / ``dict`` (see :data:`_SIDECAR_SKIP_TYPES`),
    unlike the LiveView-path builder in ``mixins/rust_bridge.py`` which
    excludes them, so a top-level-only pass left a model one level down
    completely unprotected:

    ===========================  ==========================================
    context                      ``password`` a tag handler could read
    ===========================  ==========================================
    ``{"user": u}``              filtered — ``AttributeError``
    ``{"users": [u]}``           **LEAKED** before this descent
    ``{"d": {"u": u}}``          **LEAKED** before this descent
    ``{"deep": {"a": [u]}}``     **LEAKED** before this descent
    ===========================  ==========================================

    **What this pass does NOT reach, stated because measuring it is the only
    way to know** (#1867 — a prose invariant has to be falsification-tested,
    not written until it sounds true). A model held as an ATTRIBUTE of a plain
    object is not reached: ``build_render_sidecar({"p": Presenter(user=u)})``
    hands a tag handler a raw ``p``, and ``p.user.password`` is readable. That
    is NOT a regression from this diff and NOT something the descent could fix
    — ``_protect_sidecar_value`` returns a non-model unchanged, so the
    LiveView-path builder has always had the identical exposure, and reaching
    it would mean rewriting arbitrary user objects. The two sinks differ here
    and the difference is real:

    * the TEMPLATE sink is covered regardless of shape, because
      ``Context::protect_sidecar`` re-protects after every segment —
      ``{{ p.user.password }}`` renders ``''`` and ``{{ p.user.username }}``
      renders ``alice``;
    * the CUSTOM-TAG sink is covered for models reached through containers
      (the table above) and not through arbitrary objects.

    So the honest claim is *"the build-time pass restores container parity
    with the LiveView path; the walk is what makes the template sink total"* —
    not *"one floor governs both sinks"*, which is what this docstring said
    while the container leak was live. Pinned by
    ``TestTheSerializationFloorStillHolds`` in
    ``python/tests/test_sidecar_on_all_render_paths_2501.py``.

    All three were filtered before #2501 admitted containers at all, so the
    leak was introduced by admitting them. The two-level row is why the fix is
    a full descent rather than one level: fixing only the depths a reviewer
    happened to cite leaves the next depth open, which is the shape of the
    defect rather than an instance of it.
    """
    sidecar: Dict[str, Any] = {}
    # ONE memo for the whole context, not one per key: two top-level names
    # commonly point at the same list (a queryset materialized once and bound
    # twice), and a per-key memo re-walks it per binding and hands out a
    # different proxy for each. Sharing it makes the walk linear across the
    # whole sidecar and keeps object identity, which a template comparing two
    # names can observe.
    memo: Dict[Any, Any] = {}
    for key, value in context.items():
        if value is None or isinstance(value, _SIDECAR_SKIP_TYPES):
            continue
        sidecar[key] = _protect_sidecar_tree(value, 0, memo, set())
    return sidecar


#: Depth bound for :func:`_protect_sidecar_tree`. A context nested deeper than
#: this is not a shape a template reaches by hand, and an unbounded walk over
#: an adversarial structure is a render-time DoS. Reaching the bound returns
#: the value UNPROTECTED, which is the pre-#2501 exposure for that depth and
#: not a new one — but it is logged, because a silent floor is the failure
#: mode this whole function exists to close.
_SIDECAR_MAX_DEPTH = 12


#: Exact scalar types :func:`_protect_sidecar_tree` returns as they are.
_SIDECAR_PLAIN_SCALARS = frozenset((str, int, float, bool, type(None)))


def _protect_sidecar_tree(
    value: Any,
    _depth: int = 0,
    _memo: Optional[dict] = None,
    _active: Optional[set] = None,
) -> Any:
    """:func:`_protect_sidecar_value`, applied at every depth of a container.

    Returns a NEW container rather than mutating in place: the values here are
    the caller's own live objects, and rewriting a user's list during a render
    would be a side effect of looking at it.

    A ``Manager`` / ``QuerySet`` is wrapped by :func:`_protect_sidecar_value`
    and is NOT descended into — it is not a ``list``/``dict``, so the isinstance
    checks below decline it, and descending would execute the query at
    build time on every render. ``_SidecarQuerySetProxy`` protects the models
    it yields when something actually iterates it.

    Cycles are answered by identity (``_active``), so a self-referential
    context returns the already-visited container unchanged rather than
    recursing forever — at the cycle, not 12 rebuilt levels later.

    The identity table is a MEMO, not a path-scoped visited-set (#2508 review).
    A discard-on-exit set answers true cycles but not a DAG: a container
    referenced from N places was re-traversed N times, so width compounded
    with depth and 48 shared objects took 1.8 seconds to walk — per render,
    on a structure with no cycle in it at all. Retaining each result makes
    that linear, and gives a shared model ONE proxy instead of N.

    The key carries the depth because a result is depth-dependent: a subtree
    first reached at depth 10 is truncated by the cap below, and returning
    that truncated result for the same object reached at depth 2 would
    under-protect it. Keying on `(id, depth)` bounds the work at
    `objects x _SIDECAR_MAX_DEPTH` while keeping every result honest.
    """
    if type(value) in _SIDECAR_PLAIN_SCALARS:
        # Nothing to wrap and nothing under it; most leaves of a context are these.
        return value
    protected = _protect_sidecar_value(value)
    # A proxy is terminal: it enforces the floor on its own attribute access
    # and iteration, so there is nothing under it for this pass to reach.
    if protected is not value:
        return protected
    if not isinstance(value, (list, tuple, dict, set, frozenset)):
        return value
    if _depth >= _SIDECAR_MAX_DEPTH:
        logger.debug(
            "[djust] sidecar floor stopped at depth %s for a %s; values below it are unprotected",
            _depth,
            type(value).__name__,
        )
        return value
    if _memo is None:
        _memo = {}
    if _active is None:
        _active = set()

    # Two tables, because cycle-stopping and result-reuse want opposite
    # lifetimes and an earlier version of this tried to serve both with one.
    #
    # `_active` is PATH-scoped (discarded on the way out) and keyed on id
    # ALONE: a cycle's back-edge returns to the same object at a DEEPER depth,
    # so a depth-keyed table can never see it. Seeding the depth-keyed memo
    # with the original — which is what this did first — was dead code for
    # exactly that reason: unreachable, while its comment claimed it was what
    # stopped cycles. What actually stopped them was the depth cap, 12 levels
    # of rebuilt wrapper later. Caught by instrumenting for seed reads and
    # finding zero (#2508 re-review); the cycle test stayed green with the
    # line deleted, which made it tautological by #1468.
    if id(value) in _active:
        return value

    # `_memo` is RETAINED for the whole build, and keyed on `(id, depth)`
    # because a result is depth-dependent — a subtree first reached at depth 10
    # is truncated by the cap, and reusing that for the same object at depth 2
    # would under-protect it. `[0]` pins the original alive so CPython cannot
    # recycle its id() into a different object mid-walk.
    memo_key = (id(value), _depth)
    if memo_key in _memo:
        return _memo[memo_key][1]
    _active.add(id(value))

    result: Any
    if isinstance(value, MultiValueDict):
        # A `QueryDict` / `MultiValueDict` is a dict subclass whose VALUES are
        # lists behind a last-value `items()`, and whose TYPE is the point: a
        # `{% querystring my_qd a=2 %}` handler calls `.copy()` / `.setlist()`
        # / `.urlencode()` on it (#2556). The `dict` arm below would rebuild it
        # as a plain `dict`, dropping every repeated key and every one of those
        # methods — so it gets its own arm that walks `.lists()` and rebuilds
        # THROUGH the type.
        #
        # Handing it over raw instead (the first version of #2556) reopened the
        # floor: this container is not always request data. Anything can be put
        # in one, and `MultiValueDict({"u": [user]})` handed a tag handler the
        # live `User` — `.password` read the hash — where the plain-dict arm
        # gives it a `_SidecarModelProxy`.
        result = _protect_multi_value_dict(
            value, lambda v: _protect_sidecar_tree(v, _depth + 1, _memo, _active)
        )
    elif isinstance(value, dict):
        result = {}
        for k, v in mapping_items(value):
            protected_key = _protect_sidecar_value(k)
            if protected_key is not k:
                # A Model/Manager/QuerySet used as a KEY. The floor cannot be
                # carried onto it (a proxy is not reliably hashable), and the
                # tag bridge hands this dict to a handler wholesale, so
                # `list(ctx["x"])[0].password` read the real hash. Dropping the
                # entry restores the pre-#2501 exposure on this path — which
                # was nothing at all, since these paths carried no sidecar.
                logger.debug(
                    "[djust] sidecar floor dropped a %s used as a dict key; "
                    "the entry is not reachable from a template",
                    type(k).__name__,
                )
                continue
            result[k] = _protect_sidecar_tree(v, _depth + 1, _memo, _active)
    else:
        items = [_protect_sidecar_tree(v, _depth + 1, _memo, _active) for v in value]
        if isinstance(value, tuple):
            # A namedtuple is detected by `_fields` and reconstructed
            # POSITIONALLY. Trying the single-iterable form first and falling
            # back on TypeError looks equivalent and is not: at arity 1 the
            # single-iterable form SUCCEEDS and wraps the field in the list, so
            # `P1(user)` came back as `P1(a=[proxy])` and a handler doing
            # `x.a.username` got `AttributeError: 'list' object has no
            # attribute 'username'` — the exact failure this branch exists to
            # prevent. It survived because the test used a 2-field namedtuple,
            # where the fallback path happens to be correct (#2508 re-review).
            if hasattr(value, "_fields"):
                try:
                    result = type(value)(*items)
                except TypeError:
                    # A subclass with extra required `__new__` args cannot be
                    # rebuilt; a plain tuple keeps the floor, loses the type.
                    result = tuple(items)
            else:
                try:
                    result = type(value)(items)
                except TypeError:
                    result = tuple(items)
        elif isinstance(value, (set, frozenset)):
            try:
                result = type(value)(items)
            except TypeError:
                result = value
        else:
            result = items

    _active.discard(id(value))
    _memo[memo_key] = (value, result)
    return result


def _protect_multi_value_dict(value: Any, protect_one: Callable[[Any], Any]) -> Any:
    """Apply ``protect_one`` to every value inside a ``MultiValueDict``, KEEPING
    the container's type (#2556 re-review).

    The type is load-bearing: ``{% querystring %}`` calls ``.copy()`` /
    ``.setlist()`` / ``.urlencode()`` on the object it is handed, and
    ``{{ qd.key }}`` wants ``MultiValueDict.__getitem__``'s last-value
    semantics. So this walks ``.lists()`` — the ONLY view that sees every
    repeated value, since ``items()`` shows just the last one — and rebuilds
    through ``copy()`` + ``setlist``, never through ``dict(...)``.

    Returns the ORIGINAL object untouched when nothing under it needed
    protecting, which is every real request `QueryDict` (strings and uploads).
    That keeps identity, immutability and the hot path exactly as they were
    before the floor descended here; only a container that actually holds a
    model/manager/queryset pays for a rebuild.

    ``_mutable`` is carried over because ``QueryDict.copy()`` always returns a
    MUTABLE copy: without this a rebuilt ``request.GET`` would silently start
    accepting writes Django refuses.
    """
    try:
        original_lists = [(k, list(vs)) for k, vs in value.lists()]
    except Exception:
        # A subclass whose `lists()` is not a well-behaved iterable. Falling
        # back to the plain-`dict` arm would destroy its type, so it is handed
        # over as it is — logged, because a silent floor is the failure mode
        # this function exists to close.
        logger.debug(
            "[djust] sidecar floor could not read .lists() on a %s; it is unprotected",
            type(value).__name__,
        )
        return value

    protected_lists = []
    changed = False
    for key, values in original_lists:
        new_values = [protect_one(v) for v in values]
        if any(new is not old for new, old in zip(new_values, values)):
            changed = True
        protected_lists.append((key, new_values))

    if not changed:
        return value

    rebuilt = value.copy()
    for key, values in protected_lists:
        rebuilt.setlist(key, values)
    mutable = getattr(value, "_mutable", None)
    if mutable is not None:
        rebuilt._mutable = mutable
    return rebuilt


def _protect_sidecar_value(value: Any) -> Any:
    """Wrap a value reached during the template getattr sidecar walk so the
    serialization floor keeps holding transitively (#1986 review).

    - A Django ``Model`` → ``_SidecarModelProxy`` (floor-enforcing getattr +
      a denylist-filtered ``__djust_serialize__`` for terminal conversion).
    - A ``Manager`` / ``QuerySet`` → ``_SidecarQuerySetProxy``, so the models
      it yields (``.first``/``.get``/``.all``, iteration) are themselves
      protected — otherwise ``{{ x.groups.first.user_set.first.password }}``
      or ``{% for u in qs %}{{ u.password }}{% endfor %}`` would read a raw,
      unwrapped model and leak the floor field.
    - Anything else → returned unchanged (no floor to enforce).
    """
    # `models.Manager` / `models.QuerySet`, not a function-local
    # `from django.db.models import Manager, QuerySet`. The names are the same
    # objects (asserted below, and `django.db.models` is already imported at
    # module scope), and #2501 put this function on the render hot path — it
    # now runs once per non-scalar top-level context value per render.
    # Measured on a release build: 0.40us per call with the function-local
    # import against 0.14us hoisted, ~2% of a 12.7us render.
    if isinstance(value, models.Model):
        return _SidecarModelProxy(value)
    if isinstance(value, (models.Manager, models.QuerySet)):
        return _SidecarQuerySetProxy(value)
    if isinstance(
        value,
        __import__("djust._internal.state.form_sidecar", fromlist=["_FORM_PROXIES"])._FORM_PROXIES,
    ):
        # A form proxy is for a template PATH (#3790). The leaf floor is what Python code that is not a
        # path is handed (a bridged tag's or filter's operand, a loop variable in its context), and a
        # tag is the application's own code: it gets the real form, and the real BoundField, except
        # that the BoundField of a SECRET-LIKE floor field is a blank copy (#3797).
        return __import__(
            "djust._internal.state.form_sidecar", fromlist=["unwrap_form_proxy_for_tag"]
        ).unwrap_form_proxy_for_tag(value)
    return value


# -- the closed set of kinds a floor proxy answers (#3888 review round 2) --------------------------
#
# A per-name blacklist kept leaking (`_obj`, then a bound method's `__self__`, then...). The
# structural cure is to decide by the KIND of what a read returns, in ONE function, and to keep the
# wrapped instance where no attribute read reaches it:
#
#   plain data ........ returned as it is (and a list / tuple / dict / set / frozenset of it, rebuilt)
#   model / manager / queryset .... only as its floor proxy
#   a callable ........ only as `_FlooredCall` (it exposes `alters_data`, `do_not_call_in_templates`
#                       and the ORM-call flag, and its result goes back through this function)
#   any other instance  only as `_FlooredObject` (a file field, an enum member, a presenter...)
#   a class, a module, a descriptor ... not at all (the read is refused)
_PLAIN_TYPES = frozenset({str, int, float, bool, type(None), Decimal, bytes, date, timedelta})


def _c_tzinfo_types() -> frozenset:
    """The tzinfo classes that are implemented in C (no Python function behind a method):
    ``datetime.timezone`` and, when the C accelerator is present, ``zoneinfo.ZoneInfo``."""
    found: set[type] = {_dt_timezone}
    try:
        from zoneinfo import ZoneInfo
    except ImportError:  # pragma: no cover - zoneinfo is in the standard library since 3.9
        return frozenset(found)
    if not hasattr(ZoneInfo.utcoffset, "__globals__"):
        found.add(ZoneInfo)
    return frozenset(found)


_C_TZINFO_TYPES = _c_tzinfo_types()


class _Opaque:
    """What a floor wrapper reports as ``__class__``: a class with no Python-level methods, so a reader
    that walks attributes from a wrapper finds no function (and no module namespace behind one). It
    carries nothing of the wrapped object; ``isinstance`` / ``collections.abc`` checks also consult the
    wrapper's real type, so they still work."""

    __slots__ = ()


class _OpaqueCall:
    """:class:`_Opaque` for a wrapper that is callable (``__call__`` is a C-level slot wrapper)."""

    __slots__ = ()
    __call__ = int.__add__  # type: ignore[assignment]


def _slot_accessors(cls: type, name: str) -> Any:
    """The member descriptor's own C accessors ``(get, set)`` for slot ``name`` of ``cls``.

    The wrapped object lives in a real slot (one fast read) and the class refuses EVERY
    underscore-prefixed name in its ``__getattribute__``, so the slot is reachable only through these
    two callables, which this module's own code keeps.
    """
    member = cls.__dict__[name]
    return member.__get__, member.__set__


def _floored_result(value: Any) -> Any:
    """What a floor proxy may hand back for ``value``: see the table above. ONE function."""
    kind = type(value)
    if kind in _PLAIN_TYPES:
        return value
    if kind is datetime or kind is time:
        tz = value.tzinfo
        if tz is None or type(tz) in _C_TZINFO_TYPES or type(tz) is _FloorTz:
            return value
        # a Python-defined tzinfo (pytz, dateutil...) has methods whose function carries its module's
        # namespace: the same datetime, with a tzinfo that answers the same questions and shows none
        # (the class defines its answers through ``__getattribute__``, which mypy cannot see)
        return value.replace(tzinfo=cast(Any, _FloorTz)(tz))
    if kind is UUID:
        # a UUID is a Python-defined class (its methods reach the ``uuid`` namespace); its text is
        # what a template renders
        return str(value)
    if kind is _FloorSafeText:
        return value
    if isinstance(value, SafeData) and isinstance(value, str):
        # markup that is already safe stays safe (Rust asks `isinstance(.., SafeData)`), as a str
        # whose class and methods a reader cannot reach
        return _FloorSafeText(value)
    if isinstance(value, models.Model):
        return _SidecarModelProxy(value)
    if isinstance(value, (models.Manager, models.QuerySet)):
        return _SidecarQuerySetProxy(value)
    if isinstance(
        value,
        __import__("djust._internal.state.form_sidecar", fromlist=["_FORM_PROXIES"])._FORM_PROXIES,
    ):
        # a form proxy is for a template PATH; same answer the leaf floor gives (#3790)
        return __import__(
            "djust._internal.state.form_sidecar", fromlist=["unwrap_form_proxy_for_tag"]
        ).unwrap_form_proxy_for_tag(value)
    if isinstance(value, models.Choices):
        # a TextChoices / IntegerChoices member renders as its value (`Choices.__str__`)
        return _floored_result(value.value)
    if isinstance(value, type) or isinstance(value, _ModuleType):
        raise AttributeError("a class or a module is not readable through a model")
    if kind is list:
        return [_floored_result(item) for item in value]
    if kind is tuple:
        return tuple(_floored_result(item) for item in value)
    if kind is dict:
        return {_floored_result(key): _floored_result(item) for key, item in value.items()}
    if kind is set or kind is frozenset:
        return kind(_floored_result(item) for item in value)
    if isinstance(
        value, _FlooredCall | _FlooredObject | _SidecarModelProxy | _SidecarQuerySetProxy
    ):
        return value
    if callable(value):
        return _FlooredCall(value)
    if hasattr(type(value), "__get__") or hasattr(type(value), "__set__"):
        raise AttributeError("a descriptor is not readable through a model")
    return _FlooredObject(value)


class _SidecarModelProxy:
    """Denylist-consulting wrapper for a Django ``Model`` placed in the
    template getattr sidecar (ADR-024 / #1986 review).

    The Rust template engine's sidecar walk resolves ``{{ obj.attr }}`` by raw
    ``getattr`` on live model instances — the fallback that lets reverse
    relations, managers, and methods the eager dict can't hold still render.
    Without this wrapper that walk **bypasses the serialization floor**
    (``_ALWAYS_EXCLUDED_FIELDS`` / ``DJUST_SENSITIVE_FIELDS`` / per-model
    ``djust_exclude_fields``, SECURE_DEFAULTS Pattern 1), leaking
    ``password`` / ``is_superuser`` / ``get_session_auth_hash`` to the client
    (both for explicitly-assigned models and request-scoped ``user``).

    The proxy refuses exactly what the eager path (``DjangoJSONEncoder``)
    refuses — the same field floor/allowlist via ``_field_is_serializable``
    and the same sensitive-method set — so ONE authority governs both the
    eager and the sidecar channel (#1646). Refused names raise
    ``AttributeError``; the Rust walk turns that into an empty render
    (Django's ``string_if_invalid`` default).

    Three defenses, all needed (each closed a distinct #1986-review bypass):

    1. **Field/method floor** on ``__getattr__`` — direct
       ``{{ member.password }}`` / ``{{ member.get_session_auth_hash }}``.
    2. **Transitive protection** of every returned value via
       ``_protect_sidecar_value`` — a model or manager/queryset reached deeper
       in the walk (``{{ x.groups.first.user_set.first.password }}``,
       ``{% for u in qs %}``) is itself wrapped, so it can't leak.
    3. **``__djust_serialize__``** returns a denylist-filtered dict
       (``normalize_django_value``, the SAME serializer the eager path uses),
       which the Rust ``FromPyObject`` calls instead of bulk-dumping the raw
       model's ``__dict__`` (that dump — ``lib.rs`` — filtered only
       ``_``-prefixed keys, so it leaked ``password`` for any model converted
       to a value, e.g. queryset items in a ``{% for %}``).

    ``_``-prefixed names are refused outright (Django-parity: template
    resolution never touches them) — this also closes the ``{{ obj._meta }}``
    worker segfault + ``{{ obj._meta.db_table }}`` schema disclosure. Safe
    fields, ``get_full_name``, managers, and relations delegate transparently,
    so Django-parity auto-call still works.

    Type-based field exclusion (e.g. always-drop ``BinaryField``) is a
    separate follow-up (#1987) that hardens both serialization paths.

    **What a read returns is a CLOSED SET of kinds** (#3888 review round 2), whatever the name:
    plain data (and containers of plain data, rebuilt); a model, manager or queryset only as its
    own floor proxy; a callable only as :class:`_FlooredCall`; any other instance only as
    :class:`_FlooredObject`; a class, module or descriptor not at all. The wrapped instance is
    held in a slot whose name the class refuses with every other underscore name (see
    :func:`_slot_accessors`), so no name, however spelled, hands it back. ``test_model_handle_closed_set_3888`` enumerates ``dir(model)``.
    """

    __slots__ = ("_s",)

    def __init__(self, obj: "models.Model", plain_text: bool = False) -> None:
        # [instance, denied, allowed, optout, floored-dict cell, plain text]. The three floor sets
        # are read from the model class on the FIRST attribute read, not here: a handle that is
        # only printed or serialised (`{{ u }}`) never needs them, and one is built per row.
        # `plain text` (#3936 overlay handles only): `str()` never carries `SafeData`.
        _SMP_SET(self, [obj, None, None, None, [], plain_text])

    def __getattribute__(self, name: str) -> Any:
        # EVERY instance attribute read comes through here, so the refusal is structural: any
        # underscore-prefixed name (the slot, the dunders a Python reader can walk: `__dict__`,
        # `__reduce__`, `__init_subclass__`...) is refused. Two names are answered, and neither
        # carries the instance: `__class__` is the proxy's OWN type (so `isinstance(p, SomeABC)`
        # works) and `__djust_serialize__` is the hook the engine asks for.
        if name[:1] == "_":
            if name == "__class__":
                return _Opaque
            if name == "__djust_serialize__":
                return _Hook(_smp_serialize, self)
            raise AttributeError(name)
        state = _SMP_GET(self)
        obj = state[0]
        denied = state[1]
        if denied is None:
            denied = state[1] = DjangoJSONEncoder._get_denied_fields(obj)
            state[2] = DjangoJSONEncoder._get_allowlist_fields(obj)
            state[3] = DjangoJSONEncoder._get_sensitive_optout_fields(obj)
        allowed = state[2]
        optout = state[3]
        # ONE authority (#2614): the sensitive / expensive method names and the serialization floor
        # / allowlist / opt-out, the SAME `_attr_is_serializable` call every eager loop makes, so
        # the two channels cannot drift (#1646).
        if not DjangoJSONEncoder._attr_is_serializable(name, denied, allowed, optout):
            raise AttributeError(name)
        # TYPE-based floor (#1987): refuse BinaryField / configured / encrypted field types even
        # when the NAME passes the denylist — same authority the eager path calls.
        if _field_type_excluded_for(_model_class_of(obj), name):
            raise AttributeError(name)
        value = getattr(obj, name)
        if type(value) in _PLAIN_TYPES:
            return value
        return _floored_result(value)

    def __eq__(self, other: object) -> Any:
        """Equal when the objects behind are equal (#3771).

        A proxy is a view of ONE model, so two views of it, and a view and the instance, are the same
        model. Without this ``{% perm_tag request.user obj.user %}`` compared two distinct proxies (or a
        ``SimpleLazyObject`` and a proxy) and flipped from equal to unequal when the operand became a
        proxy. Identity is all this reveals; no field is read, so the floor is unchanged.
        """
        if isinstance(other, _SidecarModelProxy):
            other = _SMP_GET(other)[0]
        return _SMP_GET(self)[0].__eq__(other)

    def __hash__(self) -> int:
        return hash(_SMP_GET(self)[0])

    def __str__(self) -> str:
        # ``{{ member }}`` normally renders via the eager dict's ``__str__``
        # key; this covers the case where a proxied related model is the
        # terminal value of a walk.
        state = _SMP_GET(self)
        text = str(state[0])
        # A render-time overlay handle (#3936) keeps LiveView's escaping: a model whose
        # ``__str__`` is a ``SafeString`` (``format_html``) prints escaped, as its serialized
        # dict always did on a LiveView. ``text[:]`` is a plain ``str`` copy of a subclass.
        return text[:] if state[5] else text

    def __repr__(self) -> str:
        # ``{% debug %}`` (#2556) ``pformat``s the context, and Django's
        # ``Model.__repr__`` is ``<Class: str(self)>`` — the same text
        # ``__str__`` above already hands out, so delegating leaks nothing
        # the proxy did not already expose.
        return repr(_SMP_GET(self)[0])

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a floor proxy cannot be pickled or copied")

    def __reduce__(self) -> Any:
        raise TypeError("a floor proxy cannot be pickled or copied")

    def __getstate__(self) -> Any:
        raise TypeError("a floor proxy cannot be pickled or copied")


_SMP_GET, _SMP_SET = _slot_accessors(_SidecarModelProxy, "_s")


class _Hook:
    """What a floor proxy answers when the ENGINE asks for ``__djust_serialize__``: a callable that
    runs the hook on its proxy and exposes nothing (not the function, not the proxy)."""

    __slots__ = ("_s",)

    def __init__(self, fn: Any, proxy: Any) -> None:
        _HK_SET(self, (fn, proxy))

    def __getattribute__(self, name: str) -> Any:
        if name == "__class__":
            return _OpaqueCall
        raise AttributeError(name)

    def __call__(self) -> Any:
        fn, proxy = _HK_GET(self)
        return fn(proxy)


_HK_GET, _HK_SET = _slot_accessors(_Hook, "_s")


class _FloorTz(_dt_tzinfo):
    """A Python-defined ``tzinfo`` as a reader may hold it. ``datetime`` calls ``utcoffset`` /
    ``dst`` / ``tzname`` on it and gets the original zone's answers; every public name a reader asks
    for is the original's, floored (a method is a call wrapper); underscore names are refused and
    ``__class__`` is :class:`_Opaque`, so no function (and no module namespace) is reachable."""

    __slots__ = ("_s",)

    def __init__(self, tz: Any) -> None:
        _FT_SET(self, tz)

    def __getattribute__(self, name: str) -> Any:
        if name[:1] == "_":
            if name == "__class__":
                return _Opaque
            raise AttributeError(name)
        return _floored_result(getattr(_FT_GET(self), name))

    def __str__(self) -> str:
        return str(_FT_GET(self))

    def __repr__(self) -> str:
        return repr(_FT_GET(self))

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a floor tzinfo cannot be pickled or copied")


_FT_GET, _FT_SET = _slot_accessors(_FloorTz, "_s")


def _safe_text_html(text: Any) -> Any:  # noqa: dead-method-allowed (handed to _Hook by reference)
    return text


class _FloorSafeText(SafeData, str):
    """Safe markup as a reader may hold it: still a ``SafeData`` ``str`` (the engine and
    ``conditional_escape`` keep treating it as safe), but its class is :class:`_Opaque` and its
    underscore names are refused, so no Python-level method of ``SafeString`` is reachable."""

    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        if name[:1] == "_":
            if name == "__class__":
                return _Opaque
            if name == "__html__":
                return _Hook(_safe_text_html, self)
            raise AttributeError(name)
        return str.__getattribute__(self, name)

    def __str__(self) -> str:
        return self


def _overlay_plain_text_handles(value: Any, memo: Dict[int, Any]) -> Any:
    """The overlay's handles (#3936): each model proxy in a floored top-level state value (the value
    itself, a list / tuple member, a QuerySet's row) rebuilt as a PLAIN-TEXT proxy, so the overlay
    never turns a ``SafeString`` ``__str__`` into unescaped markup on a LiveView.

    A QuerySet proxy is expanded to its rows here, as the engine's conversion of it would
    (``_sqp_serialize``), over the same result cache; a ``.values()`` projection stays as it is (it
    yields no rows). ``memo`` keeps one object one handle across keys.
    """
    kind = type(value)
    if kind is _SidecarModelProxy:
        obj = _SMP_GET(value)[0]
        handle = memo.get(id(obj))
        if handle is None:
            handle = memo[id(obj)] = _SidecarModelProxy(obj, plain_text=True)
        return handle
    if kind is _SidecarQuerySetProxy:
        qs, is_projection = _SQP_GET(value)
        if is_projection:
            return value
        return [_overlay_plain_text_handles(_floored_result(item), memo) for item in qs]
    if kind is list or kind is tuple:
        return kind(_overlay_plain_text_handles(item, memo) for item in value)
    return value


def _smp_serialize(self: Any) -> Any:  # noqa: dead-method-allowed (handed to _Hook by reference)
    """Denylist-filtered dict for terminal Value conversion (called by the Rust
    ``FromPyObject``). Routes through the eager serializer so a model that becomes a template
    value (queryset item, terminal model) is floor-filtered instead of ``__dict__``-dumped.

    Built once per handle and kept (#3888 review round 2): a render is a snapshot, and a model
    written to JSON for two tags (or twice for one) would otherwise be normalised twice."""
    state = _SMP_GET(self)
    cell = state[4]
    if not cell:
        cell.append(
            __import__(
                "djust._internal.state.normalizer", fromlist=["normalize_django_value"]
            ).normalize_django_value(state[0])
        )
    return cell[0]


class _FlooredCall:
    """The callable a floor proxy answers for ANY callable it would return (a model's bound method, a
    manager's ``.all``...): it calls the real thing and sends the result back through
    :func:`_floored_result`. Carries the markers the engine reads (``alters_data``,
    ``do_not_call_in_templates``, ``djust_orm_call``) and nothing else: the callable it wraps, its
    receiver and its closure are not reachable from it."""

    __slots__ = ("_s", "alters_data", "do_not_call_in_templates", "djust_orm_call")

    def __init__(self, fn: Any) -> None:
        _FC_SET(self, fn)
        self.alters_data = bool(getattr(fn, "alters_data", False))
        self.do_not_call_in_templates = bool(getattr(fn, "do_not_call_in_templates", False))
        self.djust_orm_call = isinstance(
            getattr(fn, "__self__", None), (models.Manager, models.QuerySet)
        )

    def __getattribute__(self, name: str) -> Any:
        if name == "__class__":
            return _OpaqueCall
        if name in ("alters_data", "do_not_call_in_templates", "djust_orm_call"):
            return object.__getattribute__(self, name)
        if name == "djust_requires_arguments":
            return _Hook(_fc_requires_arguments, self)
        raise AttributeError(name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return _floored_result(_FC_GET(self)(*args, **kwargs))

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a floor call wrapper cannot be pickled or copied")


_FC_GET, _FC_SET = _slot_accessors(_FlooredCall, "_s")


def _fc_requires_arguments(call: Any) -> bool:  # noqa: dead-method-allowed (handed to _Hook by reference)
    """Django's "were arguments required?" probe (``inspect.signature(fn).bind()``) for the callable
    behind ``call``, answered as a bool. The Rust engine reads it through the
    ``djust_requires_arguments`` marker, so no ``inspect.Signature`` (whose class has Python-level
    methods) is ever handed out."""
    try:
        inspect.signature(_FC_GET(call)).bind()
    except (TypeError, ValueError):
        return True
    return False


def floored_call_signature(call: Any) -> Any:
    """``inspect.signature`` of the callable behind a :class:`_FlooredCall`, for the Django-engine
    bridge walker (trusted code, never a template reader); ``None`` for anything else."""
    if type(call) is _FlooredCall:
        return inspect.signature(_FC_GET(call))
    return None


class _FlooredObject:
    """Any other instance a floor proxy returns (a file field, an enum member, a property's presenter):
    reads, calls and items go back through :func:`_floored_result`, and the object is not reachable."""

    __slots__ = ("_s",)

    def __init__(self, obj: Any) -> None:
        _FO_SET(self, obj)

    def __getattribute__(self, name: str) -> Any:
        if name[:1] == "_":
            if name == "__class__":
                return _Opaque
            raise AttributeError(name)
        return _floored_result(getattr(_FO_GET(self), name))

    def __getitem__(self, key: Any) -> Any:
        return _floored_result(_FO_GET(self)[key])

    def __iter__(self) -> Any:
        return (_floored_result(item) for item in _FO_GET(self))

    def __len__(self) -> int:
        return len(_FO_GET(self))

    def __contains__(self, item: Any) -> bool:
        return item in _FO_GET(self)

    def __bool__(self) -> bool:
        return bool(_FO_GET(self))

    def __str__(self) -> str:
        return str(_FO_GET(self))

    def __repr__(self) -> str:
        return repr(_FO_GET(self))

    def __eq__(self, other: object) -> Any:
        if isinstance(other, _FlooredObject):
            other = _FO_GET(other)
        return _FO_GET(self) == other

    def __hash__(self) -> int:
        return hash(_FO_GET(self))

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a floored object cannot be pickled or copied")


_FO_GET, _FO_SET = _slot_accessors(_FlooredObject, "_s")


def _model_proxy_class_name(proxy: Any) -> str:
    """The wrapped model's CLASS name, for the engine's carrier of a model proxy (#3888 review).

    Asked only by the Rust conversion, so a model whose ``__str__`` raises is described as
    ``RvRaises object`` (what it was before the handle) and not as ``_SidecarModelProxy object``.
    """
    return type(_SMP_GET(proxy)[0]).__name__


class _SidecarQuerySetProxy:
    """Floor-preserving wrapper for a Django ``Manager`` / ``QuerySet`` reached
    in the template getattr sidecar walk (#1986 review).

    The models a manager/queryset produces — via an auto-called method
    (``.first``/``.get``/``.latest``…), via a chained queryset (``.all``/
    ``.filter``…), or via iteration in ``{% for %}`` — must be wrapped in
    ``_SidecarModelProxy`` too, or the next segment reads a raw model and
    leaks a floor field. Attribute access returns a protected attr (or a
    call-wrapping proxy whose *result* is protected); iteration yields
    protected items. Django's template-callable guards (``alters_data`` /
    ``do_not_call_in_templates``) and the ORM-warning ``__self__`` are copied
    onto the call wrapper so the Rust auto-call path treats it exactly like
    the underlying bound method.

    **``.values()`` / ``.values_list()`` projections are refused** (#1986
    re-review, vector 5). Those querysets yield raw ``dict`` / ``tuple`` ROWS
    with no model identity, so neither this proxy nor ``_SidecarModelProxy``
    can apply the per-field floor to them — and ``.first()`` / ``.get()`` /
    iteration / positional index would each hand back an *unfiltered* row
    (leaking e.g. ``password`` via ``{% for x in qs.values %}{{ x.password }}``
    or ``{{ qs.values.first.password }}``). Rather than floor-filter every row
    escape hatch, a projection is refused wholesale in the sidecar: iteration
    is empty, attribute access raises. This is fail-closed with **zero
    regression** — a ``.values`` projection never rendered in the sidecar
    auto-call walk before ADR-024 (auto-call is new), the un-called bound
    method just stringified. Precompute projected rows in
    ``get_context_data()``, where the eager serialization floor applies.
    """

    __slots__ = ("_s",)

    def __init__(self, qs: Any) -> None:
        # A ``.values()`` / ``.values_list()`` queryset sets ``_fields`` (to a
        # possibly-empty tuple); a normal queryset / manager leaves it ``None``.
        # This is the ONLY queryset op that sets ``_fields``, so it cleanly
        # detects the projection class we must refuse.
        _SQP_SET(self, (qs, getattr(qs, "_fields", None) is not None))

    def __getattribute__(self, name: str) -> Any:
        if name[:1] == "_":
            if name == "__class__":
                return _Opaque
            if name == "__djust_serialize__":
                return _Hook(_sqp_serialize, self)
            raise AttributeError(name)
        qs, is_projection = _SQP_GET(self)
        # Refuse ALL access on a values/values_list projection — .first/.get/
        # .aggregate/etc. each return an unfiltered raw row/scalar (vector 5).
        if is_projection:
            raise AttributeError(name)
        # a method comes back as `_FlooredCall` (its result goes back through `_floored_result`),
        # a related model as its proxy, a class not at all: ONE function decides.
        return _floored_result(getattr(qs, name))

    def __iter__(self) -> Any:
        qs, is_projection = _SQP_GET(self)
        if is_projection:
            return iter(())  # refuse: projection rows have no per-field floor
        return (_floored_result(item) for item in qs)

    def __len__(self) -> int:
        qs, is_projection = _SQP_GET(self)
        if is_projection:
            return 0
        return len(qs)

    def __getitem__(self, key: Any) -> Any:
        """``qs[i]`` / ``qs[a:b]``, each result protected (#2717).

        The third half of the sequence protocol this proxy forwards, and the
        one it was missing. ``__iter__`` and ``__len__`` were here from
        #1986; ``__getitem__`` was not, and the walk that reads it —
        ``Context::walk_live``'s Django steps 1 and 3 — therefore answered
        ``VariableDoesNotExist`` for ``{{ rows.0 }}`` on any queryset the
        conversion had DECLINED to enumerate, because the object the walk
        subscripts is this proxy and not the queryset behind it. Below
        `OPAQUE_ITEM_CAP` the value stack answered instead and the gap never
        showed; #2717 removed the length exemption that kept every queryset
        below it, so the gap became the cell.

        Each result is run through ``_protect_sidecar_value`` for the reason
        ``__iter__`` runs its items through it: a bare ``qs[0]`` is a RAW
        model and the next segment (``{{ rows.0.password }}``) would read it
        unwrapped. A SLICE yields a ``list`` of models, which
        ``_protect_sidecar_value`` returns unchanged (it has no list arm), so
        the elements are protected here one at a time rather than trusting it
        to recurse.

        A ``.values()`` / ``.values_list()`` projection behaves exactly as
        its own ``__len__`` of 0 says it should: every index is out of range
        and every slice is empty. Same fail-closed refusal as ``__iter__``,
        spelled as the zero-length sequence the rest of this proxy already
        reports (vector 5 — a projection row carries no per-field floor).
        """
        qs, is_projection = _SQP_GET(self)
        if is_projection:
            if isinstance(key, slice):
                return []
            raise IndexError("index out of range")
        result = qs[key]
        if isinstance(key, slice):
            return [_floored_result(item) for item in result]
        return _floored_result(result)

    def __str__(self) -> str:
        return str(_SQP_GET(self)[0])

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a floor proxy cannot be pickled or copied")


_SQP_GET, _SQP_SET = _slot_accessors(_SidecarQuerySetProxy, "_s")


def _sqp_serialize(self: Any) -> Any:  # noqa: dead-method-allowed (handed to _Hook by reference)
    """The rows, each as its FLOOR PROXY, for terminal Value conversion (called by the Rust
    ``FromPyObject``). A ``{% for x in member.groups.all %}`` loop resolves the queryset to this
    value; the conversion carries each proxy as a live handle (#3888), so ``{{ x.name }}`` works,
    ``{{ x.password }}`` is empty (the proxy refuses it per read) and a second relation hop
    (``{{ x.user_set.count }}``) has the row to read it from. A ``.values()`` /
    ``.values_list()`` projection is refused (empty) — its rows carry no per-field floor
    (vector 5)."""
    qs, is_projection = _SQP_GET(self)
    if is_projection:
        return []
    return [_floored_result(item) for item in qs]


#: Names a floor field's ``BoundField`` refuses when a template walks to them (#3790). ``value`` /
#: ``initial`` / ``data`` read the model's value back; ``subwidgets`` (and indexing or iterating the
#: field, which are its subwidgets) carry it in ``widget.value``; ``as_text`` / ``as_textarea`` /
#: ``as_hidden`` swap in a widget that PRINTS it (``ReadOnlyPasswordHashWidget`` does not). The form's
#: own rendering (``{{ form.password }}``, ``as_p``, ``as_widget``) is the widget the view author
#: chose and is not refused.
_FLOOR_BOUND_FIELD_ATTRS = frozenset(
    {"value", "initial", "data", "subwidgets", "as_text", "as_textarea", "as_hidden"}
)

#: The form attributes that hold a model's values keyed by FIELD NAME: a floor field's key is dropped
#: from the copy a template walks (the form itself is never mutated: ``initial`` is what a disabled
#: field validates against).
_FLOOR_FORM_DICT_ATTRS = frozenset({"initial", "data", "cleaned_data"})

_FORM_CLASSES: Optional[tuple] = None


def _form_classes() -> tuple:
    """``(BoundField, BaseForm, BaseFormSet, BaseModelForm)``, imported on first use: ``django.forms``
    is not needed by anything that renders no form, and this runs once per template path segment."""
    global _FORM_CLASSES
    if _FORM_CLASSES is None:
        from django.forms import BaseForm
        from django.forms.boundfield import BoundField
        from django.forms.formsets import BaseFormSet
        from django.forms.models import BaseModelForm

        _FORM_CLASSES = (BoundField, BaseForm, BaseFormSet, BaseModelForm)
    return _FORM_CLASSES
