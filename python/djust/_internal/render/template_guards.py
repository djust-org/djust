"""Django's template-callable guard markers (#2507).

A leaf module by design: it imports nothing from djust, so
``djust.components.base`` and ``djust._context_provider`` can both use it
without touching the ``live_view -> components.base`` cycle that
``_context_provider`` was extracted to break. ``djust.decorators``
re-exports :func:`alters_data` as the public spelling.
"""

import logging
import threading
from collections import OrderedDict
from typing import Any, Callable, TypeVar

from django.utils.functional import LazyObject, empty

logger = logging.getLogger("djust._template_guards")

F = TypeVar("F", bound=Callable[..., Any])


def alters_data(func: F) -> F:
    """Stamp Django's ``alters_data`` marker on a mutating method.

    Django's ``Variable._resolve_lookup`` refuses to auto-call any callable
    carrying ``alters_data`` — it is what stops ``{{ obj.delete }}`` in a
    template from deleting the row, and Django stamps it on ``Model.save`` /
    ``Model.delete`` / ``QuerySet.delete`` / ``QuerySet.update`` for exactly
    that reason. djust honours the same marker in ONE place,
    ``Context::maybe_call`` (``crates/djust_core/src/context.rs``), so a
    method wearing it is never invoked by a template on any render path.

    Spelled as a decorator rather than Django's ``method.alters_data = True``
    trailer because ``djust.components.base`` is an ADR-023 strict-typing
    island, where assigning an attribute to a function is an ``[attr-defined]``
    error. ``setattr`` keeps the marker out of the type checker's way while
    producing the identical runtime shape: ``getattr(bound_method,
    "alters_data", False)`` is ``True``, because attribute lookup on a bound
    method falls through to the underlying function.

    Marks the method for TEMPLATE auto-call only. Direct Python calls —
    ``component.update(**props)`` from ``ComponentMixin.update_component``,
    the framework's own ``mount`` / ``unmount`` lifecycle dispatch — are
    completely unaffected.
    """
    setattr(func, "alters_data", True)
    return func


#: Method names a template must never auto-call on a component (#2507).
#:
#: Every one mutates: ``mount`` / ``unmount`` run the component's lifecycle,
#: ``update`` rewrites its props, ``trigger_update`` re-enters the PARENT
#: view's ``_trigger_update`` mid-render, and ``clear_context_providers``
#: empties the provider registry the rest of the render reads.
#:
#: ``render`` and ``get_context_data`` are deliberately ABSENT: they are
#: read-only, ``{{ c.render }}`` is a documented spelling (#2501), and
#: stamping them would break the very cell that issue exists to fix.
ALTERS_DATA_COMPONENT_METHODS = frozenset(
    {"mount", "unmount", "update", "trigger_update", "clear_context_providers", "save_state"}
)


class TemplateMutatorGuard:
    """Re-stamp ``alters_data`` on every subclass override of a mutator.

    ``alters_data`` is an attribute of the FUNCTION, so a subclass that
    overrides the method gets a fresh function object without it — and
    overriding is not an edge case here, it is the documented way to use a
    component (``unmount``'s own docstring says *"Override this method to
    perform cleanup actions"*). Stamping only the base methods therefore
    guards almost nobody: the measured case was a component whose overridden
    ``unmount`` ran its user-authored cleanup during ``{{ c.unmount }}``,
    with the base method already marked.

    So the guard has to attach to the NAME on the class rather than to one
    function object. ``__init_subclass__`` runs at class-creation time for
    every subclass at any depth, which makes the marker a property of the
    method name for the whole hierarchy — the structural cure rather than N
    correct copies (#1646).

    A subclass that deliberately wants a mutator template-callable can undo
    it explicitly with ``setattr(MyComponent.thing, "alters_data", False)``;
    nothing here is a lock, only a default that fails closed.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in ALTERS_DATA_COMPONENT_METHODS:
            # `cls.__dict__`, not `getattr`: an INHERITED method already
            # carries the marker, and re-stamping it through `getattr` would
            # walk to the base function and set the attribute a second time
            # for every subclass ever defined.
            attr = cls.__dict__.get(name)
            if attr is None:
                continue
            # A `staticmethod` / `classmethod` wrapper is not the function the
            # guard is read from; Django's check sees the underlying one.
            func = getattr(attr, "__func__", attr)
            if callable(func):
                alters_data(func)


#: The two markers, in the order ``djust_core::template_call_guard`` and Django's
#: ``Variable._resolve_lookup`` read them: ``do_not_call_in_templates`` first.
_CALL_MARKERS = ("do_not_call_in_templates", "alters_data")


def refused_marker(obj: Any) -> str | None:
    """The marker that forbids a template to call ``obj``, else ``None`` (#3815).

    The Python statement of the rule ``djust_core::template_call_guard`` states in
    Rust for the serializers (#3772, #3778): a callable carrying a truthy
    ``do_not_call_in_templates`` or ``alters_data`` is never called on a template's
    behalf. It READS the two attributes and nothing else -- ``obj`` is not called,
    and neither is anything it returns.

    One deliberate difference from the Rust read: Django's own lookup is
    ``getattr(obj, name, False)``, which swallows only ``AttributeError``, and the
    Rust read treats any error as "no marker". Here a marker read that raises
    anything else REFUSES (the name of the marker is returned), because this
    function guards a call that has side effects and a descriptor that cannot say
    whether it is a mutator must not be taken for one that is not.
    """
    for marker in _CALL_MARKERS:
        try:
            if getattr(obj, marker, False):
                return marker
        except Exception:
            return marker
    return None


#: ``"module.Type.method"`` keys already warned about, so a refusal that repeats on every
#: LiveView event logs once per process, not once per render. Bounded, least recently seen
#: first out (#3928): a program that makes classes dynamically cannot grow it without limit,
#: and a NEW refusal past the bound is still logged (it evicts the oldest key, which may then
#: be logged once more if it recurs) instead of being dropped for the rest of the process.
_WARNED: "OrderedDict[str, None]" = OrderedDict()
_WARNED_CAP = 256
_WARNED_LOCK = threading.Lock()


def _log_label(text: Any) -> str:
    """``text`` as one printable log token: never raises, never a second line (#3928).

    A type's ``__module__`` / ``__qualname__`` are whatever its class body set; anything but an
    exact ``str`` becomes ``"?"`` (a ``str`` subclass can override ``__format__`` / ``__str__`` /
    ``isprintable`` to raise or to lie, review of #4068) and a control character (a newline that
    would forge a second log line) is written as its escape.
    """
    if type(text) is not str:
        return "?"
    if text.isprintable():
        return text
    return text.encode("unicode_escape").decode("ascii")


def _logged_type(owner: Any) -> type:
    """The type to name for ``owner``: a ``LazyObject``'s wrapped object's, when it is set.

    ``type(SimpleLazyObject(...))`` is the proxy class for every wrapped type, so keying on it
    would log the first refusal through a lazy object and none after it (#3928). The wrapped
    object is read from the instance dict (no proxy call, no ``_setup``); an unevaluated lazy
    object is named as the proxy.
    """
    kind = type(owner)
    for _ in range(8):  # a lazy object wrapping a lazy object ...
        if not issubclass(kind, LazyObject):
            break
        try:
            wrapped = object.__getattribute__(owner, "__dict__").get("_wrapped", empty)
        except Exception:  # noqa: BLE001 -- a hostile class: name the proxy
            break
        if wrapped is empty:
            break
        owner, kind = wrapped, type(wrapped)
    return kind


def _type_attr(kind: type, name: str) -> Any:
    """``kind.<name>``, or ``None`` when reading it raises (a metaclass property can)."""
    try:
        return getattr(kind, name, None)
    except Exception:  # noqa: BLE001 -- a hostile metaclass: the label becomes "?"
        return None


def warn_refused_once(where: str, owner: Any, name: str, marker: str) -> None:
    """Log, once per (type, method) per process, that a template-reachable call was refused.

    Only the type name, the method name and the marker are logged: never the object, its
    ``str()`` or an exception (the log-exposure pin). The type's names are read defensively
    (:func:`_log_label`), so a class with a hostile ``__module__`` or a newline in its name
    cannot make the refusal raise or forge a log line.
    """
    kind = _logged_type(owner)
    module = _log_label(_type_attr(kind, "__module__"))
    qualname = _log_label(_type_attr(kind, "__qualname__"))
    key = f"{module}.{qualname}.{name}"
    with _WARNED_LOCK:
        if key in _WARNED:
            _WARNED.move_to_end(key)
            return
        _WARNED[key] = None
        while len(_WARNED) > _WARNED_CAP:
            _WARNED.popitem(last=False)
    logger.warning(
        "%s: %s.%s() is marked %s and was not called by a template (#3815)",
        where,
        qualname,
        name,
        marker,
    )


def _reset_refusal_log() -> None:
    """Forget what was warned about (for tests)."""
    with _WARNED_LOCK:
        _WARNED.clear()


def call_method_for_template(obj: Any, name: str, default: Any = "") -> Any:
    """``obj.<name>()`` when a template may call it, else ``default`` (#3815).

    For the framework's own fixed-name calls on an object a template supplied
    (``user.get_full_name()`` in the component tags). The method is looked up
    once, the markers are read off that bound method, and it is called only when
    neither forbids it, exactly as ``Variable._resolve_lookup`` would have treated
    ``{{ user.get_full_name }}`` -- except that Django prints ``string_if_invalid``
    for a refused call and this returns ``default``. Exceptions the method raises
    propagate, as they did before the guard.
    """
    method = getattr(obj, name, None)  # bound ONCE: the method checked is the method called
    if not callable(method):
        return default
    marker = refused_marker(method)
    if marker is not None:
        warn_refused_once("component tag", obj, name, marker)
        return default
    return method()
