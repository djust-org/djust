"""Versioned public parameter contracts addressed by native dispatch owner.

This module is also the one discovery of the handlers a class declares
(ADR-037 D1): dispatch's ``_event_methods`` and every check, audit and tool
that lists handlers resolve names through ``declared_handlers``.

Only declarations are inspected. No template context, defaults, properties,
mounts or event handlers are evaluated. This manifest is advisory client input,
never an authorization decision or a replacement for server validation.

The manifest is wire version 2 (#4307): distinct contracts and handler tables
are listed once, and each owner row names its table. Its caps are the
``MAX_*`` constants below.
"""

import hashlib
import inspect
import json
import operator
import types
import weakref
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from djust._class_snapshot import namespace
from djust._internal.transport.parameter_contract import ContractError
from djust.decorators import is_event_handler, is_push_only, is_server_function
from djust.validation import (
    get_handler_coercion,
    get_strict_handler_contract,
)

_ABSENT = object()


def _instance_dict(owner: Any) -> dict[str, Any]:
    descriptor = inspect.getattr_static(owner, "__dict__", _ABSENT)
    if descriptor is _ABSENT:
        return {}
    if type(descriptor) not in (types.GetSetDescriptorType, types.MemberDescriptorType):
        raise ContractError("Public contracts require ordinary instance storage.")
    return descriptor.__get__(owner, type(owner))


_METHOD_TYPES = (types.FunctionType, staticmethod, classmethod)


class DeclaredHandler(NamedTuple):
    """One handler a class exposes, as its declaration resolves it."""

    name: str
    member: Any  # The class attribute: a function, staticmethod or classmethod.
    function: types.FunctionType
    owner: type  # The class in the MRO whose attribute resolves the name.


# Stands in for a view instance when binding a method: compilation reads only
# the declaration, and a bound method shares the runtime's cache entry.
DECLARATION_OWNER = object()


def declaration_method(member: Any, function: Any, cls: type) -> Any:
    """The callable shape dispatch compiles for a declaration: bound unless a
    staticmethod, never to a constructed view."""
    if isinstance(member, staticmethod):
        return function
    if isinstance(member, classmethod):
        return types.MethodType(function, cls)
    return types.MethodType(function, DECLARATION_OWNER)


def view_stop(klass: type) -> bool:
    """Views resolve handlers through their whole MRO."""
    return False


def component_stop(klass: type) -> bool:
    """Component handlers stop at the framework component bases."""
    from djust.components.base import LiveComponent

    return klass is LiveComponent or bool(klass.__dict__.get("_djust_framework_component_base"))


def _class_members(cls: type, stop: Callable[[type], bool]) -> dict[str, tuple[Any, type]]:
    """Every attribute ``cls`` declares up to ``stop``, nearest class first."""
    members: dict[str, tuple[Any, type]] = {}
    for klass in cls.__mro__:
        if stop(klass):
            break
        for name, member in namespace(klass).items():  # #3151
            members.setdefault(name, (member, klass))
    return members


def _function(member: Any) -> Any:
    return member.__func__ if type(member) in (staticmethod, classmethod) else member


def declared_handlers(
    cls: type,
    stop: Callable[[type], bool] = view_stop,
    *,
    server_functions: bool = False,
    decorated: bool = False,
) -> Iterator[DeclaredHandler]:
    """The public event handlers ``cls`` declares, nearest first, in MRO order.

    The same resolution dispatch uses, over the class alone: a nearer attribute
    shadows a farther one even when it is not a handler, and only Python's own
    method types count. Nothing is instantiated and no descriptor is called.
    ``server_functions`` also yields ``@server_function`` methods, and
    ``decorated`` any public method carrying djust decorator metadata (a
    ``@debounce`` without ``@event_handler`` still publishes client metadata).
    """
    for name, (member, owner) in _class_members(cls, stop).items():
        if name.startswith("_") or type(member) not in _METHOD_TYPES:
            continue
        function = _function(member)
        if (
            is_event_handler(function)
            or (server_functions and is_server_function(function))
            or (decorated and "_djust_decorators" in vars(function))
        ) and not is_push_only(cls, name, function):
            # A push-only name is never a browser handler, even when an
            # override of it carries @event_handler (#3002).
            yield DeclaredHandler(name, member, function, owner)


def _mro_lookup(cls: type, name: str) -> Any:
    """The class-level half of ``inspect.getattr_static``: the first entry
    for ``name`` in ``cls.__mro__``, or ``_ABSENT``."""
    for base in cls.__mro__:
        found = base.__dict__.get(name, _ABSENT)
        if found is not _ABSENT:
            return found
    return _ABSENT


def _is_data_descriptor(value: Any) -> bool:
    """``inspect.getattr_static``'s test: ``__get__`` plus ``__set__`` OR
    ``__delete__`` on the value's type. Either one makes the class attribute
    win over the instance dictionary."""
    kind = type(value)
    return _mro_lookup(kind, "__get__") is not _ABSENT and (
        _mro_lookup(kind, "__set__") is not _ABSENT
        or _mro_lookup(kind, "__delete__") is not _ABSENT
    )


# ``Py_TPFLAGS_IMMUTABLETYPE``: built-in and extension types whose attributes
# cannot be set, so a snapshot of them can never go stale.
_IMMUTABLE_TYPE = 1 << 8


def _dict_snapshot(cls: type) -> tuple[type, tuple[str, ...], tuple[Any, ...]]:
    # One atomic copy, so keys and values come from the same instant (#3151).
    current = namespace(cls)
    return (cls, tuple(current), tuple(current.values()))


class _ClassPlan:
    """Everything ``_event_methods`` needs from the CLASSES, resolved once.

    ``inspect.getattr_static`` walks the MRO for every public name, and the
    manifest is rebuilt on every render (#3075): for a typical LiveView that
    was ~1 ms per frame, longer than the render itself. Only the instance
    storage varies between calls, so the class half is resolved here and the
    instance half is re-applied per call, exactly as ``getattr_static`` would.

    ``fresh()`` re-checks both MROs (a reassigned ``__bases__``) and every
    class dict in them, keys in order and values by identity, plus the classes
    of the descriptors the plan resolved. A hot view replacement (a new
    class), a monkeypatched, added, deleted or swapped attribute therefore
    rebuilds the plan instead of serving a stale one.
    """

    __slots__ = (
        "entries",
        "mros",
        "names",
        "relevant",
        "snapshot",
        "types",
        "tags",
        "handlers",
        "root_manifest",
    )

    def __init__(self, owner_type: type, declaration_type: type, bound_component: bool) -> None:
        from djust._class_snapshot import version_tags

        # The class OBJECTS this plan was built for; see ``_class_plan``.
        self.types = (owner_type, declaration_type)
        # Per-class results for an owner whose instance holds nothing the
        # handler lookup reads (#4409); see ``_class_level``. They live and
        # die with the plan, which is rebuilt whenever a class it covers changes.
        self.handlers: dict[str, Any] | None = None
        self.root_manifest: tuple[dict[str, Any] | None] | None = None
        # Snapshot BEFORE resolving: a class changed while the plan is being
        # built then fails the very next ``fresh()`` rather than never. The
        # version tags (#4400) are read before the dictionaries for the same reason.
        tags = version_tags((owner_type, declaration_type))
        self.mros = ((owner_type, owner_type.__mro__), (declaration_type, declaration_type.__mro__))
        classes = dict.fromkeys(owner_type.__mro__ + declaration_type.__mro__)
        snapshot = [_dict_snapshot(cls) for cls in classes if not cls.__flags__ & _IMMUTABLE_TYPE]
        # The one class-level discovery (ADR-037 D1), shared with the checks.
        stop = component_stop if bound_component else view_stop
        members = {
            name: member for name, (member, _) in _class_members(declaration_type, stop).items()
        }
        entries = []
        for name, member in members.items():
            if name.startswith("_"):
                continue
            wrapper = _mro_lookup(owner_type, name)
            data = wrapper is not _ABSENT and _is_data_descriptor(wrapper)
            entries.append((name, member, wrapper, data, _may_resolve(member, wrapper)))
        self.entries = tuple(entries)
        self.names = frozenset(members)
        # The names whose instance storage ``_event_methods`` reads (#4402).
        self.relevant = frozenset(
            name for name, _member, _wrapper, data, maybe in entries if maybe or not data
        )
        # The data-descriptor verdicts depend on the descriptors' own classes
        # (their dicts AND their MROs). Immutable types (``str``, ``function``,
        # ``property``, ...) can never gain ``__set__``/``__delete__``, so they
        # are left out; they were most of the check's cost.
        mros = list(self.mros)
        for _name, _member, wrapper, _data, _maybe in entries:
            if wrapper is _ABSENT:
                continue
            kind = type(wrapper)
            if kind.__flags__ & _IMMUTABLE_TYPE or kind in classes:
                continue
            if tags:
                tags += version_tags((kind,)) or (0,)
            mros.append((kind, kind.__mro__))
            for cls in kind.__mro__:
                if cls not in classes and not cls.__flags__ & _IMMUTABLE_TYPE:
                    classes[cls] = None
                    snapshot.append(_dict_snapshot(cls))
        self.mros = tuple(mros)
        self.snapshot = tuple(snapshot)
        self.tags = tags if all(tags) else ()

    def fresh(self) -> bool:
        from djust._class_snapshot import version_tags

        # Fast path (#4400): unchanged version tags of every class whose MRO
        # the plan holds mean unchanged dictionaries all the way up.
        if self.tags:
            tags = version_tags(cls for cls, _ in self.mros)
            if tags == self.tags:
                return True
            if not self._dicts_unchanged():
                return False
            if tags:
                self.tags = tags  # unchanged under new tags: compare with those next
            return True
        return self._dicts_unchanged()

    def _dicts_unchanged(self) -> bool:
        for cls, mro in self.mros:
            # By identity: ``!=`` on the tuples would ask a metaclass's ``__eq__``.
            now = cls.__mro__
            if len(now) != len(mro) or not all(map(operator.is_, now, mro)):
                return False
        for cls, keys, values in self.snapshot:
            # Compared against a copy: iterating the live namespace races a
            # first-use cache written by another thread (#3151). A write that
            # lands fails the comparison, and the plan is rebuilt.
            current = namespace(cls)
            if (
                len(current) != len(values)
                or tuple(current) != keys
                or not all(map(operator.is_, current.values(), values))
            ):
                return False
        return True


# Plans hold the classes (and their functions, whose ``__class__`` cells point
# back at the class), so a weak-keyed cache could never let a replaced class
# go. A bounded plain dict does: hot view replacement strands at most this many
# old plans, and an app with more (owner, declaration) pairs than this merely
# rebuilds plans, which is the pre-cache cost, never a wrong answer.
#
# Keyed by ``id()`` of the two classes, and every hit checks the plan was built
# for those very class objects. Keyed by the classes themselves, the lookup
# used their ``__eq__`` / ``__hash__``: under a metaclass that defines them (by
# name, say) two distinct classes shared one plan, and one class's handlers
# were listed for the other. The plan holds both classes, so their ids cannot
# be reused while it lives.
_PLAN_LIMIT = 512
_PLANS: dict[tuple[int, int, bool], _ClassPlan] = {}


def _class_plan(owner_type: type, declaration_type: type, bound_component: bool) -> _ClassPlan:
    key = (id(owner_type), id(declaration_type), bound_component)
    plan = _PLANS.get(key)
    if (
        plan is None
        or plan.types[0] is not owner_type
        or plan.types[1] is not declaration_type
        or not plan.fresh()
    ):
        plan = _ClassPlan(owner_type, declaration_type, bound_component)
        if len(_PLANS) >= _PLAN_LIMIT:
            _PLANS.clear()
        _PLANS[key] = plan
    return plan


def _may_resolve(member: Any, wrapper: Any) -> bool:
    """Whether the class-level value ``_event_methods`` resolves for this name
    (``wrapper`` when present, else ``member``) can ever be a handler.

    Only a method type whose function carries djust decorator metadata, or a
    bound method, can (``_resolve_method``); any other class attribute never
    is. Read when the plan is built: like the plan, it does not see a
    ``_djust_decorators`` attribute added to a function after that.
    """
    value = member if wrapper is _ABSENT else wrapper
    if type(value) is types.MethodType:
        return True
    if type(value) not in _METHOD_TYPES:
        return False
    function = value.__func__ if type(value) in (staticmethod, classmethod) else value
    return hasattr(function, "_djust_decorators")


def _resolve_method(
    owner: Any, name: str, member: Any, in_storage: bool, binding_class: type
) -> Any:
    """The dispatchable event handler ``member`` resolves to, or None."""
    if type(member) in _METHOD_TYPES:
        function = member.__func__ if type(member) in (staticmethod, classmethod) else member
        if not is_event_handler(function):
            return None
        # Only Python's known method descriptors are executed, never an
        # application property or custom descriptor during discovery.
        method = member if in_storage else member.__get__(owner, binding_class)
    elif type(member) is types.MethodType:
        method = member
    else:
        return None
    return method if is_event_handler(method) else None


def _event_methods(owner: Any) -> dict[str, Any]:
    from djust.components.base import BoundComponent

    bound_component = isinstance(owner, BoundComponent)
    storage = _instance_dict(owner)
    declaration = storage["_descriptor"] if bound_component else owner
    owner_type, declaration_type = type(owner), type(declaration)
    plan = _class_plan(owner_type, declaration_type, bound_component)

    methods = {}
    for name, member, wrapper, wrapper_is_data, maybe in plan.entries:
        # Dispatch resolves real wrapper attributes before forwarding to the
        # descriptor. This includes None and instance-assigned callables.
        # Same precedence as ``inspect.getattr_static(owner, name)``: a data
        # descriptor on the class, then the instance storage, then the class.
        in_storage = name in storage
        if not maybe and (wrapper_is_data or not in_storage):
            # Resolved from the class alone, and nothing there can be a
            # handler (#4400): most of a view's public names.
            continue
        if in_storage and not wrapper_is_data:
            wrapper = storage[name]
        if wrapper is _ABSENT:
            method = _resolve_method(owner, name, member, in_storage, declaration_type)
        else:
            method = _resolve_method(owner, name, wrapper, in_storage, owner_type)
        if method is not None and not is_push_only(declaration, name, method):
            methods[name] = method
    # Names only the instance holds. Anything but a function or method there
    # can never resolve to a handler, so only those take the full lookup.
    for name, value in storage.items():
        if (
            type(name) is not str  # not an attribute name (#4143)
            or name.startswith("_")
            or name in plan.names
            or type(value) not in (_METHOD_TYPES + (types.MethodType,))
        ):
            continue
        wrapper = inspect.getattr_static(owner, name, _ABSENT)
        member = value if wrapper is _ABSENT else wrapper
        binding_class = declaration_type if wrapper is _ABSENT else owner_type
        method = _resolve_method(owner, name, member, True, binding_class)
        if method is not None and not is_push_only(declaration, name, method):
            methods[name] = method

    if bound_component:
        meta = inspect.getattr_static(declaration_type, "Meta", None)
        event = inspect.getattr_static(meta, "event", None) if isinstance(meta, type) else None
        if (
            isinstance(event, str)
            and not event.startswith("_")
            and event not in plan.names
            and event not in storage
            and inspect.getattr_static(owner, event, _ABSENT) is _ABSENT
        ):
            methods[event] = owner._meta_event_handler(event)
    return methods


def handler_metadata(method: Any) -> dict[str, Any]:
    """The decorator metadata a bound handler publishes to the client.

    The parameters come from the handler's compiled contract (no server
    default values, and a copy, never the shared decorator dictionaries).
    """
    decorators = method._djust_decorators
    metadata = dict(decorators)
    key = "event_handler" if "event_handler" in metadata else "server_function"
    if key in metadata:
        parameters = list(get_strict_handler_contract(method).metadata())
        item = dict(metadata[key])
        item.pop("parameter_policy", None)
        item.update(
            params=parameters,
            param_names=[p["name"] for p in parameters],
            required=[p["name"] for p in parameters if p["required"]],
            optional=[p["name"] for p in parameters if not p["required"]],
        )
        metadata[key] = item
    return metadata


def published_handlers(view: Any) -> dict[str, Any]:
    """Every decorated method a view publishes client metadata for, bound, by name.

    Event handlers are exactly the ones dispatch resolves (``_event_methods``);
    server functions and other decorated methods come from the same
    class-level discovery. No property or other descriptor is evaluated.
    """
    from djust._class_snapshot import class_fact

    methods = dict(_event_methods(view))
    storage = _instance_dict(view)
    # The class-level discovery, kept per class while its dictionaries are
    # unchanged (#4400): every page load published the same list.
    for handler in class_fact(type(view), "published_declared_handlers", _published_declared):
        if handler.name not in methods and handler.name not in storage:
            methods[handler.name] = handler.member.__get__(view, type(view))
    return {name: methods[name] for name in sorted(methods)}


def _published_declared(cls: type) -> tuple[DeclaredHandler, ...]:
    return tuple(declared_handlers(cls, view_stop, server_functions=True, decorated=True))


#: Each owner's handler table with the inputs it was built from (#4402).
_HANDLER_TABLES: "weakref.WeakKeyDictionary[Any, tuple[tuple[Any, ...], dict[str, Any]]]" = (
    weakref.WeakKeyDictionary()
)


def _handler_inputs(owner: Any) -> tuple[Any, ...]:
    """Everything ``_event_methods`` reads for ``owner`` (#4402), compared by identity.

    The class plan (a new object whenever a class it covers changes), the
    component's declaration, and each instance value it consults: the values
    of the plan's names that the instance can override, and every function or
    method the instance holds. Equal inputs resolve to the same handlers.
    """
    from djust.components.base import BoundComponent

    bound_component = isinstance(owner, BoundComponent)
    storage = _instance_dict(owner)
    declaration = storage["_descriptor"] if bound_component else owner
    plan = _class_plan(type(owner), type(declaration), bound_component)
    relevant = plan.relevant
    method_types = _METHOD_TYPES + (types.MethodType,)
    read = [
        (name, value)
        for name, value in storage.items()
        if name in relevant or type(value) in method_types
    ]
    held = tuple((name, _held(value)) for name, value in read)
    # Whether the table depends on the classes alone (#4409): the owner is its
    # own declaration and nothing it holds changes what ``_event_methods``
    # resolves. A held value is inert when the lookup skips its name (not a
    # ``str``, or ``_private``), or when the name is not one the class plan
    # resolves and the value is no event handler, so the instance-only pass
    # resolves it to nothing. Django's ``View.setup()`` (``self.head =
    # self.get``) is the common case. Anything else keeps the per-instance path.
    names = plan.names
    class_level = declaration is owner and all(
        type(name) is not str
        or name.startswith("_")
        or (name not in names and not _may_be_handler(value))
        for name, value in read
    )
    # The cache must not keep its owner alive: a view is its own declaration.
    return (plan, None if declaration is owner else declaration, held, class_level)


def _may_be_handler(value: Any) -> bool:
    """Whether a held function or method could resolve to an event handler.
    Asked of the value and of the function it wraps, so it errs towards yes."""
    return is_event_handler(value) or is_event_handler(getattr(value, "__func__", None))


def _held(value: Any) -> Any:
    """``value`` by identity, weakly where it can be: a bound method held by
    its owner would otherwise keep the owner alive from the cache. The id
    rides along because a freed value's id can be reused."""
    try:
        return (id(value), weakref.ref(value))
    except TypeError:
        return (id(value), value)


def _same_value(a: Any, b: Any) -> bool:
    if a[0] != b[0]:
        return False
    first, second = a[1], b[1]
    if isinstance(first, weakref.ref):
        return isinstance(second, weakref.ref) and first() is not None and first() is second()
    return first is second


def _same_inputs(a: tuple[Any, ...], b: tuple[Any, ...]) -> bool:
    if a[0] is not b[0] or a[1] is not b[1] or len(a[2]) != len(b[2]):
        return False
    return all(x[0] == y[0] and _same_value(x[1], y[1]) for x, y in zip(a[2], b[2]))


def _detached(value: Any) -> Any:
    """A copy of a handler table's JSON-shaped records: callers own their manifest."""
    if type(value) is dict:
        return {key: _detached(item) for key, item in value.items()}
    if type(value) is list:
        return [_detached(item) for item in value]
    return value


def _class_level(inputs: tuple[Any, ...]) -> bool:
    """Whether a handler table depends on the classes alone (#4409): then it
    is a function of the class plan, the same for every instance of the class.
    Decided by ``_handler_inputs``."""
    return bool(inputs[3])


def _handlers(owner: Any, inputs: tuple[Any, ...] | None = None) -> dict[str, Any]:
    """The manifest's handler table for one owner.

    Built again only when ``_handler_inputs`` changed: the manifest goes out
    with every render frame, and its tables were rebuilt from the class plan
    on each one (#4402). When the table depends on the classes alone it is
    kept on the class plan, so a new instance of the class (every page load
    and every mount) does not build it again (#4409).
    """
    if inputs is None:
        inputs = _handler_inputs(owner)
    if _class_level(inputs):
        plan = inputs[0]
        table = plan.handlers
        if table is None:
            table = _build_handlers(owner)
            plan.handlers = _detached(table)
            return table
        return _detached(table)
    try:
        cached = _HANDLER_TABLES.get(owner)
    except TypeError:  # not weakly referenceable or not hashable
        cached = None
    if cached is not None and _same_inputs(cached[0], inputs):
        return _detached(cached[1])
    result = _build_handlers(owner)
    try:
        _HANDLER_TABLES[owner] = (inputs, _detached(result))
    except TypeError:
        pass  # not weakly referenceable or not hashable: built on every call
    return result


def _build_handlers(owner: Any) -> dict[str, Any]:
    result = {}
    for name, method in _event_methods(owner).items():
        result[name] = {
            "policy": "strict",
            "coerce_types": get_handler_coercion(method),
            "parameters": list(get_strict_handler_contract(method).metadata()),
        }
    return result


def parameter_contract_manifest(root: Any) -> dict[str, Any] | None:
    """Snapshot currently registered native owners for a mount frame.

    The root uses (None, None); root components use (None, component_id);
    registered embedded children use (view_id, None). Nested component routing
    is not implied: the current child dispatcher resolves handlers on the child.
    Returns ``None`` when the tree declares no handlers at all.

    Every render frame carries it, so the encoded manifest is kept per root,
    weakly, with the owners and the handler inputs it was built from (#4402):
    while those are the same objects, the call returns a copy of it instead of
    resolving and encoding every table again. No owner is kept alive by it,
    and every caller gets its own copy.

    The result is wire version 2 (#4307): each distinct contract and handler
    table is listed once and each owner row names its table, so the manifest
    grows with the distinct declarations, not with the rows of a collection.
    See ``_encode_manifest`` for the layout and the caps.
    """
    storage = _instance_dict(root)
    from djust._internal.state.component_state import wire_id

    registered: list[tuple[Any, str | None, str | None]] = [(root, None, None)]
    for key, component in storage.get("_components", {}).items():
        # Keyed by the id the page carries (``data-component-id``), which the
        # client looks up: for an explicit view's interactive component that is
        # its tagged wire id, not the registry key (#4046).
        registered.append(
            (
                component,
                None,
                wire_id(component) if getattr(component, "_derived_id", False) else key,
            )
        )
    for key, child in storage.get("_child_views", {}).items():
        if _instance_dict(child).get("_djust_child_disposed", False):
            continue
        registered.append((child, key, None))
    root_id = storage.get("_view_id")

    inputs = _manifest_inputs(registered, root_id)
    if inputs is not None and len(registered) == 1:
        # A root alone, whose handler table depends on its classes alone: the
        # encoded manifest is the same for every instance of the class, so it
        # is kept on the class plan (#4409). The per-root cache below missed on
        # the first frame of every page load and mount, each a new instance.
        root_inputs = inputs[1][0][3]
        if _class_level(root_inputs):
            plan = root_inputs[0]
            kept = plan.root_manifest
            if kept is None:
                handlers = _handlers(root, root_inputs)
                manifest = (
                    _encode_manifest(
                        [{"view_id": None, "component_id": None, "handlers": handlers}]
                    )
                    if handlers
                    else None
                )
                plan.root_manifest = kept = (_detached(manifest),)
            return _detached(kept[0])
    if inputs is not None:
        try:
            cached = _MANIFESTS.get(root)
        except TypeError:  # not weakly referenceable or not hashable
            cached, inputs = None, None
        if cached is not None and _same_manifest_inputs(cached[0], inputs):
            return _detached(cached[1])

    owners = []
    total_handlers = 0
    for owner, view_id, component_id in registered:
        handlers = _handlers(owner)
        total_handlers += len(handlers)
        owners.append({"view_id": view_id, "component_id": component_id, "handlers": handlers})
    if total_handlers == 0:
        manifest = None
    else:
        if any(
            value is not None and (type(value) is not str or not value)
            for owner in owners
            for value in (owner["view_id"], owner["component_id"])
        ):
            raise ContractError("Invalid registered parameter contract owner.")
        if any(
            (owner["view_id"] is None and owner["component_id"] is None)
            or (root_id is not None and owner["view_id"] == root_id)
            for owner in owners[1:]
        ):
            raise ContractError("Ambiguous registered parameter contract owner.")
        manifest = _encode_manifest(owners)
    if inputs is not None:
        try:
            _MANIFESTS[root] = (inputs, _detached(manifest))
        except TypeError:
            pass  # not weakly referenceable or not hashable: built on every call
    return manifest


#: Each root's last encoded manifest with the inputs it was built from (#4402).
_MANIFESTS: "weakref.WeakKeyDictionary[Any, tuple[tuple[Any, ...], dict[str, Any] | None]]" = (
    weakref.WeakKeyDictionary()
)


def _manifest_inputs(
    registered: list[tuple[Any, str | None, str | None]], root_id: Any
) -> tuple[Any, ...] | None:
    """What one manifest is built from; None when an owner cannot be held weakly."""
    rows = []
    for owner, view_id, component_id in registered:
        try:
            ref = weakref.ref(owner)
        except TypeError:
            return None
        rows.append((ref, view_id, component_id, _handler_inputs(owner)))
    return (root_id, tuple(rows))


def _same_manifest_inputs(a: tuple[Any, ...], b: tuple[Any, ...]) -> bool:
    if a[0] != b[0] or len(a[1]) != len(b[1]):
        return False
    for (ref_a, view_a, comp_a, in_a), (ref_b, view_b, comp_b, in_b) in zip(a[1], b[1]):
        owner = ref_a()
        if (
            owner is None
            or owner is not ref_b()
            or view_a != view_b
            or comp_a != comp_b
            or not _same_inputs(in_a, in_b)
        ):
            return False
    return True


# Bounds on one encoded manifest (#4307). Module constants so tests can lower
# them; each one raises ``ContractError`` with a redacted message.
MAX_CONTRACTS = 1024  # distinct contract records
MAX_HANDLER_TABLES = 1024  # distinct handler tables
MAX_HANDLERS = 10000  # entries summed over the distinct tables
MAX_DECLARATION_BYTES = 65536  # json of [contracts, handlers]
MAX_OWNERS = 10000  # owner rows
MAX_MANIFEST_BYTES = 1 << 20  # the whole encoded manifest


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _owner_order(owner: dict[str, Any]) -> tuple[bool, str, bool, str]:
    view_id, component_id = owner["view_id"], owner["component_id"]
    return (view_id is not None, view_id or "", component_id is not None, component_id or "")


def _encode_manifest(owners: list[dict[str, Any]]) -> dict[str, Any]:
    """Encode collected owners as wire version 2.

    ``{"version": 2, "digest", "contracts", "handlers", "owners"}``:
    ``contracts`` lists each distinct ``{"coerce_types", "parameters"}`` record
    once; ``handlers`` lists each distinct ``{name: contract index}`` table
    once; ``owners`` holds one ``[view_id, component_id, table index]`` row per
    owner, root first. ``digest`` is a blake2b-64 hex of the canonical body: a
    public content hash that lets a transport name a manifest the client
    already holds, never a security token.
    """
    if len(owners) > MAX_OWNERS:
        raise ContractError("Public parameter contract manifest exceeds the owner limit.")
    contracts: list[dict[str, Any]] = []
    contract_index: dict[str, int] = {}
    tables: list[dict[str, int]] = []
    table_index: dict[str, int] = {}
    rows: list[list[Any]] = []
    entries = 0
    for owner in sorted(owners, key=_owner_order):
        table = {}
        for name, record in sorted(owner["handlers"].items()):
            wire = {"coerce_types": record["coerce_types"], "parameters": record["parameters"]}
            key = _canonical(wire)
            index = contract_index.get(key)
            if index is None:
                if len(contracts) >= MAX_CONTRACTS:
                    raise ContractError(
                        "Public parameter contract manifest exceeds the contract limit."
                    )
                index = contract_index[key] = len(contracts)
                contracts.append(wire)
            table[name] = index
        key = _canonical(table)
        index = table_index.get(key)
        if index is None:
            if len(tables) >= MAX_HANDLER_TABLES:
                raise ContractError("Public parameter contract manifest exceeds the table limit.")
            entries += len(table)
            if entries > MAX_HANDLERS:
                raise ContractError("Public parameter contract manifest exceeds the handler limit.")
            index = table_index[key] = len(tables)
            tables.append(table)
        rows.append([owner["view_id"], owner["component_id"], index])
    if len(_canonical([contracts, tables]).encode("utf-8")) > MAX_DECLARATION_BYTES:
        raise ContractError("Public parameter contract metadata limit exceeded.")
    body = {"version": 2, "contracts": contracts, "handlers": tables, "owners": rows}
    blob = _canonical(body).encode("utf-8")
    if len(blob) > MAX_MANIFEST_BYTES:
        raise ContractError("Public parameter contract manifest exceeds the size limit.")
    return {**body, "digest": hashlib.blake2b(blob, digest_size=8).hexdigest()}


def expand_parameter_manifest(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """The owners of a v2 manifest in the v1 per-owner shape, for tests only.

    ``[{"view_id", "component_id", "handlers": {name: {"policy": "strict",
    "coerce_types", "parameters"}}}]`` in the manifest's row order. Never use
    it on a production path: the wire stays deduplicated.
    """
    contracts = manifest["contracts"]
    tables = manifest["handlers"]
    return [
        {
            "view_id": view_id,
            "component_id": component_id,
            "handlers": {
                name: {"policy": "strict", **contracts[index]}
                for name, index in tables[table].items()
            },
        }
        for view_id, component_id, table in manifest["owners"]
    ]


def elide_sent_manifest(holder: Any, frame: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """(frame to send, digest to record after a successful send) (#4307).

    A frame whose manifest has the digest ``holder`` last sent goes out with
    the digest string in its place (a shallow copy; the caller's dict is not
    touched). Any other manifest goes out in full, and its digest is returned
    for the caller to record once the bytes have been sent.
    """
    manifest = frame.get("parameter_contracts")
    if type(manifest) is not dict or not isinstance(manifest.get("digest"), str):
        return frame, None
    digest = manifest["digest"]
    if getattr(holder, "_parameter_contract_sent", None) == digest:
        return {**frame, "parameter_contracts": digest}, None
    return frame, digest
