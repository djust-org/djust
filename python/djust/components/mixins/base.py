"""
ComponentMixin — base class for per-component interactive mixins.

Provides the instance registry pattern: each mixin manages multiple
instances of the same component type, routed by component_id.

State is stored as TypedState subclasses — dict subclasses with typed
property access.  They serialize as plain dicts through djust's pipeline
while giving IDE autocomplete and type safety.

Mixin state should only contain UI state (which item is open, which tab
is active), never application data or secrets.
"""

from typing import Any, Dict, Optional, Type, TypeVar

from ..._class_snapshot import attribute_names

__all__ = ["ComponentMixin", "TypedState"]

_TS = TypeVar("_TS", bound="TypedState")


#: Field names TypedState cannot take: it calls these dict methods on itself. Every
#: other dict method name (``items``, ``values``, ``keys`` ...) is a valid field: djust
#: reads a state through the unbound ``dict`` methods, never the instance's (#4134).
_RESERVED_FIELD_NAMES = {
    "get": "TypedState reads every field with self.get()",
    "update": "TypedState sets the values it is created with through self.update()",
}


def state_dict(state: Any) -> Dict[str, Any]:
    """A component state as a plain ``dict``, read without its own methods (#4134).

    A TypedState field may be named after a dict method (``items``, ``values``,
    ``keys`` ...), which replaces that method on the instance, so code that saves,
    encodes or walks a state must not call ``state.items()``. This reads it through
    the unbound ``dict`` methods. ``json.dumps`` walks a dict subclass with the
    instance's ``items()``, so encode ``state_dict(state)``, not the state.
    """
    if isinstance(state, dict):
        return dict(dict.items(state))
    return dict(state.items())


class TypedState(dict):
    """Dict subclass with typed property access from class annotations.

    Subclasses declare annotated class attributes with defaults::

        class AccordionState(TypedState):
            active: str = ""
            multiple: bool = False

    Instances behave as dicts (JSON-serializable through djust's pipeline)
    while providing typed attribute access::

        state = AccordionState(active="s1")
        state.active        # "s1"  — IDE autocomplete works
        state["active"]     # "s1"  — dict access also works
        state.active = "s2" # sets both the property and the dict key

    **Dirty tracking:** Mutations via ``__setitem__`` set ``_dirty = True``
    when the value actually changes.  The render caching system checks this
    flag to skip re-rendering unchanged components.  ``_cached_html`` is
    cleared on any mutation, and ``_render_hash`` tracks the state hash
    of the last successful render.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in list(cls.__annotations__):
            if name.startswith("_"):
                continue
            if name in _RESERVED_FIELD_NAMES:
                # TypedState reads and writes its own fields through ``self.get``
                # and ``self.update``; a field of that name replaces the method
                # with a property, so the class cannot work at all (#4134).
                raise TypeError(
                    "%s.%s: a TypedState field cannot be named %r: %s, and the field "
                    "would replace that method. Rename the field."
                    % (cls.__qualname__, name, name, _RESERVED_FIELD_NAMES[name])
                )
            default = getattr(cls, name, None)
            cls._make_property(name, default)

    @classmethod
    def _make_property(cls, name: str, default: Any) -> None:
        def getter(self: "TypedState", _name: str = name, _default: Any = default) -> Any:
            return self.get(_name, _default)

        def setter(self: "TypedState", value: Any, _name: str = name) -> None:
            self[_name] = value

        setattr(cls, name, property(getter, setter))

    def __setitem__(self, key: str, value: Any) -> None:
        if not key.startswith("_"):
            old = self.get(key)
            if old != value:
                object.__setattr__(self, "_dirty", True)
                object.__setattr__(self, "_cached_html", None)
        super().__setitem__(key, value)

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()
        object.__setattr__(self, "_dirty", True)
        object.__setattr__(self, "_cached_html", None)
        object.__setattr__(self, "_render_hash", None)
        # Set defaults from annotations, then override with kwargs
        fields: Dict[str, None] = {}
        for klass in reversed(type(self).__mro__):
            if issubclass(klass, TypedState):
                fields.update(dict.fromkeys(klass.__annotations__))
        for name in fields:
            if name.startswith("_"):
                continue
            default = getattr(type(self), name, None)
            if isinstance(default, property) and default.fget is not None:
                # Get the actual default from the closure
                self[name] = default.fget(self)
            else:
                self[name] = default
        self.update(kwargs)
        # Clean after initialization — first render will pick up defaults
        object.__setattr__(self, "_dirty", True)

    @classmethod
    def from_dict(cls: Type[_TS], d: Dict[str, Any]) -> _TS:
        """Rehydrate a plain dict (from djust deserialization) into a TypedState."""
        if isinstance(d, cls):
            return d
        return cls(**d)


class ComponentMixin:
    """Base for per-component interactive mixins.

    Subclasses set ``component_name`` (e.g. ``"accordion"``) and declare
    a class-level ``{name}_instances = None`` attribute.  The base class
    provides helpers to initialise and look up instance state.
    """

    component_name = ""

    def _instances_attr(self) -> str:
        """Return the attribute name for this mixin's instance dict."""
        return f"{self.component_name}_instances"

    def _get_instances(self) -> Dict[str, Any]:
        """Return the current instances dict, or empty dict if unset."""
        instances: Optional[Dict[str, Any]] = getattr(self, self._instances_attr())
        return instances or {}

    def _get_instance(self, instance_id: str) -> Any:
        """Return state for a single instance, or empty dict."""
        return self._get_instances().get(instance_id, {})

    def _get_typed_instance(self, instance_id: str, state_class: Type[_TS]) -> Optional[_TS]:
        """Return a typed instance, rehydrating from plain dict if needed.

        After djust serializes and deserializes state, TypedState subclasses
        become plain dicts.  This method converts them back and stores the
        rehydrated object so subsequent access is fast.

        When multiple mixins are composed on the same class, ``component_name``
        may resolve to only one of them via the MRO.  To handle this, the
        method first tries the ``component_name``-based dict and, if the
        instance is not found there, scans all ``*_instances`` attributes.
        """
        instances = self._get_instances()
        inst = instances.get(instance_id)
        if inst is None:
            # Fallback: search all *_instances dicts (multi-mixin composition)
            for attr in attribute_names(self):  # dir() races class writes (#3151)
                if attr.endswith("_instances") and attr != self._instances_attr():
                    other = getattr(self, attr, None)
                    if isinstance(other, dict) and instance_id in other:
                        instances = other
                        inst = other[instance_id]
                        break
            if inst is None:
                return None
        if not isinstance(inst, state_class):
            inst = state_class.from_dict(inst)
            instances[instance_id] = inst
        return inst

    def _resolve_component_id(
        self, component_id: Optional[str], instances_attr: Optional[str] = None
    ) -> Optional[str]:
        """Resolve component_id, falling back to the sole instance if empty.

        When only one instance of a component type is registered and no
        component_id is provided (common when a page has a single accordion,
        modal, etc.), automatically route to that instance rather than
        requiring the caller to pass component_id explicitly.

        Args:
            component_id: The explicitly provided component_id.
            instances_attr: Optional attribute name to use instead of the
                default ``_instances_attr()`` (for multi-mixin correctness).
        """
        if component_id:
            return component_id
        instances: Dict[str, Any]
        if instances_attr:
            instances = getattr(self, instances_attr, None) or {}
        else:
            instances = self._get_instances()
        if len(instances) == 1:
            return next(iter(instances))
        return component_id

    def _init_instances(self) -> Dict[str, Any]:
        """Initialise the instances dict if it is None.

        Returns the (possibly newly created) instances dict.
        """
        attr = self._instances_attr()
        if getattr(self, attr) is None:
            setattr(self, attr, {})
        result: Dict[str, Any] = getattr(self, attr)
        return result
