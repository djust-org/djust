"""Split-module facade helper preserving ``monkeypatch.setattr`` propagation (#4530).

When a large module (``serialization.py``, ``runtime.py``, ``websocket.py``) is
decomposed into focused internal submodules under ``djust._internal.*``, tests
and downstream code may still monkeypatch attributes on the original facade
module (e.g. ``monkeypatch.setattr(serialization, "holds_form", spy)``).

Installing :class:`SplitFacadeModule` on the facade module ensures that any
``setattr`` / ``delattr`` on the facade updates every backing submodule that
holds that attribute in its own ``__dict__``, and restores it identically on
undo.
"""

from __future__ import annotations

import sys
import types
from typing import Any, Tuple


class SplitFacadeModule(types.ModuleType):
    """Module subclass that mirrors attribute writes/deletes to backing submodules."""

    _facade_submodules: Tuple[types.ModuleType, ...] = ()

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name == "_facade_submodules":
            return
        for sub in self._facade_submodules:
            if name in sub.__dict__:
                setattr(sub, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name == "_facade_submodules":
            return
        for sub in self._facade_submodules:
            if name in sub.__dict__:
                delattr(sub, name)


def install_facade(module_name: str, *submodules: types.ModuleType) -> None:
    """Upgrade ``sys.modules[module_name]`` in place to propagate writes to ``submodules``."""
    for sub in submodules:
        if not isinstance(sub, types.ModuleType):
            raise TypeError(
                f"install_facade({module_name!r}) expected ModuleType, got {type(sub).__name__}"
            )
    mod = sys.modules.get(module_name)
    if mod is None:
        return
    if not isinstance(mod, SplitFacadeModule):
        mod.__class__ = SplitFacadeModule
    object.__setattr__(mod, "_facade_submodules", tuple(submodules))
