"""Static checks and audit records for the local binding attributes (ADR-045)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

# A ``djust._internal.render.template_bindings.Element``. Not imported, even for type checking:
# ``_template_bindings`` imports this module, and CodeQL reports any
# module-level import cycle (py/unsafe-cyclic-import).
Element = Any

SCOPE = "data-dj-local"
BIND = "data-dj-local-bind"
SINKS = frozenset({"hidden", "aria-selected", "aria-pressed", "aria-expanded"})
ROOTS = ("dj-root", "dj-view", "dj-sticky-root", "data-djust-embedded")
KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_BYTES = 2048


@dataclass
class LocalDeclaration:
    file: str
    line: int
    kind: str
    dynamic: bool = False
    sinks: list[str] = field(default_factory=list)
    server_events: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _object(raw: str) -> dict[str, Any] | None:
    if len(raw.encode("utf-8", errors="replace")) > MAX_BYTES:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _seed(raw: str) -> dict[str, Any] | None:
    value = _object(raw)
    if value is None or len(value) > 16:
        return None
    if any(not KEY.fullmatch(key) or type(item) not in (bool, str) for key, item in value.items()):
        return None
    return value


def _scope(element: Element) -> tuple[bool, dict[str, Any] | None]:
    from djust._internal.render.template_bindings import is_dynamic

    for node in (element, *element.ancestors()):
        raw = node.attr(SCOPE)
        if raw is not None:
            dynamic = node.dynamic_attrs or is_dynamic(raw)
            return dynamic, None if dynamic else _seed(raw)
        if node.dynamic_attrs:
            return True, None
        if any(node.has(root) for root in ROOTS):
            break
    return False, None


def _expression(value: Any) -> tuple[str, str, str | None] | None:
    if isinstance(value, str):
        return "bool", value, None
    if not isinstance(value, list):
        return None
    if len(value) == 2 and value[0] == "not" and isinstance(value[1], str):
        return "not", value[1], None
    if len(value) == 3 and value[0] in ("eq", "ne") and all(isinstance(v, str) for v in value):
        return value[0], value[1], value[2]
    return None


def _check_bindings(element: Element, declaration: LocalDeclaration, raw: str) -> None:
    from djust._internal.render.template_bindings import is_dynamic

    bindings = _object(raw)
    if bindings is None:
        if not is_dynamic(raw):
            declaration.problems.append("Use a JSON object of presentation bindings within 2 KiB.")
        return
    dynamic, seed = _scope(element)
    declaration.dynamic |= dynamic
    ignored = {item.strip() for item in (element.attr("dj-ignore-attrs") or "").split(",")}
    for attribute, expression in bindings.items():
        if is_dynamic(attribute):
            continue
        if attribute not in SINKS:
            declaration.problems.append(
                "Use hidden, aria-expanded, aria-pressed, or aria-selected."
            )
            continue
        declaration.sinks.append(attribute)
        competing = attribute in ignored or (
            attribute == "hidden" and element.has("data-djust-activity")
        )
        if competing and not element.dynamic_attrs:
            declaration.problems.append("Give the bound attribute a single client owner.")
            continue
        match = _expression(expression)
        if match is None:
            declaration.problems.append("Use a boolean key, not, eq, or ne for a binding.")
            continue
        if dynamic:
            continue
        op, key, literal = match
        if is_dynamic(key) or (literal is not None and is_dynamic(literal)):
            continue
        expected_type = bool if op in ("bool", "not") else str
        if seed is None or type(seed.get(key)) is not expected_type:
            declaration.problems.append(
                "Declare the bound key with the required type in its scope."
            )
            continue
        value = seed[key]
        result = {
            "bool": bool(value),
            "not": not value,
            "eq": value == literal,
            "ne": value != literal,
        }[op]
        initial = element.attr(attribute)
        if element.dynamic_attrs or (initial is not None and is_dynamic(initial)):
            continue
        matches = (
            element.has(attribute) == result
            if attribute == "hidden"
            else initial == str(result).lower()
        )
        if not matches:
            declaration.problems.append("Render the matching initial attribute before hydration.")


def _check_commands(element: Element, declaration: LocalDeclaration, raw: str) -> None:
    from djust._internal.render.template_bindings import EVENT_NAME, is_dynamic

    try:
        commands = json.loads(raw)
    except (ValueError, RecursionError):
        if not is_dynamic(raw):
            declaration.problems.append("Use a valid local JS Command array.")
        return
    if not isinstance(commands, list):
        declaration.problems.append("Use a valid local JS Command array.")
        return
    dynamic, seed = _scope(element)
    declaration.dynamic |= dynamic
    unanswered = False
    for command in commands:
        if not isinstance(command, list) or not command:
            continue
        op = command[0]
        args = command[1] if len(command) > 1 and isinstance(command[1], dict) else {}
        event = args.get("event")
        if op == "push" and isinstance(event, str) and EVENT_NAME.fullmatch(event):
            declaration.server_events.append(event)
        if op == "push":
            unanswered = False
        if op not in ("set_local", "toggle_local"):
            continue
        optimistic = args.get("optimistic", False)
        if not isinstance(optimistic, bool):
            declaration.problems.append("Use true or false for optimistic.")
        unanswered |= optimistic is True
        key = args.get("key")
        value = args.get("value")
        if (isinstance(key, str) and is_dynamic(key)) or (
            isinstance(value, str) and is_dynamic(value)
        ):
            continue
        kind = bool if op == "toggle_local" else type(value)
        if (
            not isinstance(key, str)
            or not KEY.fullmatch(key)
            or kind not in (bool, str)
            or (not dynamic and (seed is None or type(seed.get(key)) is not kind))
        ):
            declaration.problems.append(
                "Use a local command with a declared key and matching type."
            )
    if unanswered:
        declaration.problems.append("Follow an optimistic local command with a push.")


def scan(
    elements: list[Element], locate: Callable[[int], tuple[str, int]]
) -> list[LocalDeclaration]:
    from djust._internal.render.template_bindings import is_dynamic

    declarations = []
    for element in elements:
        for attr, raw in element.attrs:
            if attr == SCOPE:
                kind = "scope"
            elif attr == BIND:
                kind = "binding"
            elif (
                attr.split(".", 1)[0] == "dj-click"
                and raw.lstrip().startswith("[")
                and ('"set_local"' in raw or '"toggle_local"' in raw)
            ):
                kind = "command"
            else:
                continue
            match = re.search(r"(?<![\w:-])%s\s*=" % re.escape(attr), element.raw, re.IGNORECASE)
            file, line = locate(element.offset + (match.start() if match else 0))
            dynamic = is_dynamic(raw)
            entry = LocalDeclaration(file, line, kind, dynamic=dynamic or element.dynamic_attrs)
            if kind == "scope" and not dynamic and _seed(raw) is None:
                entry.problems.append(
                    "Use a JSON object within 2 KiB with up to 16 named booleans or strings."
                )
            elif kind == "binding":
                _check_bindings(element, entry, raw)
            elif kind == "command":
                _check_commands(element, entry, raw)
            declarations.append(entry)
    return declarations
