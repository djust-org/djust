"""Where djust's core imports the component library and theming (read by the ratchet test).

Run it to print the current baseline: ``python python/djust/tests/_core_import_boundary.py``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
OUTSIDE = ("components", "theming")

#: Parts of the package that are not core: the two libraries themselves, the tests, and the tools
#: and integrations that exist to serve them. Everything else is core, so a new package is core
#: until someone lists it here.
NOT_CORE = frozenset({"components", "theming", "tests", "management", "checks", "admin_ext", "mcp"})

#: The component RUNTIME: what a ``LiveComponent`` is, not any component. It lives under
#: ``components/`` for its public import path, and core may import it.
RUNTIME = frozenset({"djust.components.base", "djust.components._interactive"})


def imported_modules(source: str, package: list[str]) -> list[str]:
    """Every absolute dotted name ``source`` imports, at module level or inside a function.

    ``from . import x`` counts as ``package.x``; an import under ``TYPE_CHECKING`` does not count,
    because it never runs.
    """
    tree = ast.parse(source)
    typing_only: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            typing_only.update(id(child) for stmt in node.body for child in ast.walk(stmt))
    found: list[str] = []
    for node in ast.walk(tree):
        if id(node) in typing_only:
            continue
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            if module in ("djust", ".".join(package)):
                found.extend(f"{module}.{alias.name}" for alias in node.names)
            else:
                found.append(module)
    return found


def crossings(package_dir: Path = PACKAGE) -> dict[str, dict[str, int]]:
    """``{core file: {outside module: how many imports}}``, the component runtime aside."""
    result: dict[str, dict[str, int]] = {}
    for path in sorted(package_dir.rglob("*.py")):
        relative = path.relative_to(package_dir)
        if relative.parts[0] in NOT_CORE:
            continue
        counts: dict[str, int] = {}
        package = ["djust", *relative.parent.parts]
        for name in imported_modules(path.read_text(encoding="utf-8"), package):
            parts = name.split(".")
            if (
                len(parts) > 1
                and parts[0] == "djust"
                and parts[1] in OUTSIDE
                and name not in RUNTIME
            ):
                counts[name] = counts.get(name, 0) + 1
        if counts:
            result[relative.as_posix()] = dict(sorted(counts.items()))
    return result


if __name__ == "__main__":
    print(json.dumps(crossings(), indent=2))
