"""What djust's own classes give a view, read from djust itself (#4532).

A view in the workspace is only parsed, never imported. Its djust bases are
part of the running server, so their context names, handlers and parameters
come from the classes: nothing here repeats a list that would go out of date.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional, Set, Tuple


@dataclass(frozen=True)
class FrameworkHandler:
    """An ``@event_handler`` a djust class defines, and where."""

    function: Any
    file_path: Path
    line: int  # 0-based
    owner_class: str


@dataclass(frozen=True)
class FrameworkClass:
    """A djust class that a workspace class inherits from."""

    is_view: bool
    context_names: frozenset[str]
    handlers: Mapping[str, FrameworkHandler]


def _context_names(cls: type) -> Set[str]:
    from djust._internal.exposure.core import ExposureError, provider_contracts_for

    names: Set[str] = set()
    for owner in cls.__mro__:
        names.update(vars(owner).get("_djust_injects_context") or ())
    try:
        for contract in provider_contracts_for(cls):
            names.update(contract.rendered)
    except ExposureError:
        pass  # The class cannot be a view as it stands; its manifest is not usable.
    return names


def _handlers(cls: type) -> Mapping[str, FrameworkHandler]:
    found = {}
    for owner in reversed(cls.__mro__):
        for name, value in list(vars(owner).items()):
            metadata = getattr(value, "_djust_decorators", None)
            if not isinstance(metadata, dict) or "event_handler" not in metadata:
                continue
            function = inspect.unwrap(value)
            code = getattr(function, "__code__", None)
            if code is None:
                continue
            found[name] = FrameworkHandler(
                function=function,
                file_path=Path(code.co_filename),
                line=max(0, code.co_firstlineno - 1),
                owner_class=owner.__name__,
            )
    return MappingProxyType(found)


def _import(target: str) -> Any:
    """The object at ``target`` (a dotted path inside djust), or ``None``.

    Only djust's own modules are imported, from the djust that runs the server.
    """
    parts = target.split(".")
    if parts[0] != "djust":
        return None
    for split in range(len(parts), 0, -1):
        module_name = ".".join(parts[:split])
        try:
            value: Any = sys.modules.get(module_name) or importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        except Exception:  # noqa: BLE001 - e.g. a module that needs Django settings
            return None
        try:
            for part in parts[split:]:
                value = getattr(value, part)
        except Exception:  # noqa: BLE001 - a lazy export that needs Django settings
            return None
        return value
    return None


@functools.lru_cache(maxsize=512)
def framework_class(target: str) -> Optional[FrameworkClass]:
    """What the djust class at ``target`` supplies, or ``None`` when it cannot be read."""
    cls = _import(target)
    if not isinstance(cls, type):
        return None
    from djust.components.base import LiveComponent
    from djust.live_view import LiveView

    names = _context_names(cls)
    if issubclass(cls, LiveComponent):
        names.add("component_id")  # written by LiveComponent.render()
    return FrameworkClass(
        is_view=issubclass(cls, (LiveView, LiveComponent)),
        context_names=frozenset(names),
        handlers=_handlers(cls),
    )


def processor_names(path: str) -> Optional[Tuple[str, ...]]:
    """The names one of Django's own context processors supplies, or ``None``."""
    from djust._internal.exposure.unsupplied import _KNOWN_PROCESSOR_KEYS

    known = _KNOWN_PROCESSOR_KEYS.get(path)
    return None if known is None else tuple(sorted(known))
