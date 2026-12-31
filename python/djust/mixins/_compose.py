"""Helper for composing secondary mixin classes into consolidated LiveView bases (#4530).

Binds the exact function, property, classmethod, staticmethod, and attribute
objects from each source mixin onto a target base class in MRO precedence order.
This shrinks ``LiveView.__mro__`` without altering method identity, docstrings,
or standalone import/subclass compatibility of the source mixins.
"""

from typing import Iterable, Tuple, Type

from djust._class_snapshot import namespace

_SKIP_ATTRS = frozenset(
    {
        "__dict__",
        "__weakref__",
        "__doc__",
        "__module__",
        "__annotations__",
        "__firstlineno__",
        "__static_attributes__",
        "__init__",
        "__parameters__",
        "__orig_bases__",
    }
)


def compose_mixins(target_cls: Type[object], sources: Iterable[Type[object]]) -> Type[object]:
    """Attach all non-dunder members from ``sources`` onto ``target_cls`` in order.

    Existing attributes already defined on ``target_cls`` (or bound by an earlier
    source in ``sources``) take precedence, preserving the original left-to-right
    MRO resolution order.
    """
    source_tuple: Tuple[Type[object], ...] = tuple(sources)
    bound = set(namespace(target_cls))
    for src in source_tuple:
        for name, obj in namespace(src).items():
            if name in _SKIP_ATTRS or name in bound:
                continue
            setattr(target_cls, name, obj)
            bound.add(name)
    setattr(target_cls, "_composed_mixins", source_tuple)
    return target_cls
