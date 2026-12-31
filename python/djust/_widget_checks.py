"""Shared static inspection for widget checks and audit."""

from dataclasses import dataclass, field
from typing import Any

from djust.widgets import ACTION_NAME, WIDGET_ID, WIDGET_NAME


@dataclass
class WidgetDeclaration:
    file: str
    line: int
    name: str | None = None
    widget_id: str | None = None
    actions: dict[str, str | None] = field(default_factory=dict)
    dynamic: bool = False
    branches: tuple[tuple[int, int], ...] = ()
    repeated: bool = False
    problems: list[str] = field(default_factory=list)


def read_widget(
    node: Any, file: str, line: int, branches: tuple[tuple[int, int], ...], repeated: bool
) -> WidgetDeclaration:
    from djust._internal.render.template_bindings import _DYNAMIC, _LITERAL, _tag_argument

    entry = WidgetDeclaration(file, line, branches=branches, repeated=repeated)
    name_kind, name = _tag_argument(node, "name")
    id_kind, widget_id = _tag_argument(node, "id")
    props_kind, _ = _tag_argument(node, "props")
    entry.dynamic = _DYNAMIC in (name_kind, id_kind)
    if name_kind is _LITERAL and isinstance(name, str) and WIDGET_NAME.fullmatch(name):
        entry.name = name
    elif name_kind is not _DYNAMIC:
        entry.problems.append("Supply a registered widget name.")
    if id_kind is _LITERAL and isinstance(widget_id, str) and WIDGET_ID.fullmatch(widget_id):
        entry.widget_id = widget_id
    elif id_kind is not _DYNAMIC:
        entry.problems.append("Supply a stable HTML id.")
    if props_kind is _LITERAL:
        entry.problems.append("Pass a JSON object through the props argument.")
    for option in node.kwargs:
        if option in ("id", "name", "props"):
            continue
        action = option.removeprefix("on_")
        if not option.startswith("on_") or not ACTION_NAME.fullmatch(action):
            entry.problems.append("Use on_<action>=<handler> for each widget action.")
            continue
        kind, handler = _tag_argument(node, option)
        if kind is _DYNAMIC:
            entry.dynamic = True
            entry.actions[action] = None
        elif isinstance(handler, str) and ACTION_NAME.fullmatch(handler):
            entry.actions[action] = handler
        else:
            entry.problems.append(f"Action {action!r} requires a LiveView handler name.")
    return entry


def widget_inventory(
    declarations: list[WidgetDeclaration], *, handlers: set[str] | None
) -> list[dict[str, Any]]:
    """Describe known facts and diagnostics without exposing props or payloads."""
    if not declarations:
        return []
    from django.contrib.staticfiles import finders

    from djust.widgets import widget_assets

    assets, _ = widget_assets()
    paths = {
        assets[entry.name]
        for entry in declarations
        if entry.name is not None and entry.name in assets
    }
    missing_assets = {path for path in paths if not finders.find(path)}
    seen: dict[str, list[WidgetDeclaration]] = {}
    result = []
    for entry in declarations:
        problems = list(entry.problems)
        asset = assets.get(entry.name) if entry.name is not None else None
        if entry.name is not None and asset is None:
            problems.append("Register the literal widget name in DJUST_WIDGETS.")
        if asset in missing_assets:
            problems.append("Install the widget's JavaScript asset in Django staticfiles.")
        if entry.widget_id is not None:
            prior = seen.setdefault(entry.widget_id, [])
            if entry.repeated:
                problems.append("Derive the widget id from the row's stable key inside a loop.")
            elif any(_compatible(entry, other) for other in prior):
                problems.append("Give each widget on the page a unique id.")
            prior.append(entry)
        if handlers is not None:
            for action, handler in entry.actions.items():
                if handler is not None and handler not in handlers:
                    problems.append(
                        f"Map action {action!r} to a browser-callable LiveView handler."
                    )
        result.append(
            {
                "file": entry.file,
                "line": entry.line,
                "widget": entry.name,
                "id": entry.widget_id,
                "asset": asset,
                "actions": entry.actions,
                "status": "invalid"
                if problems
                else (
                    "unresolved"
                    if entry.dynamic or (handlers is None and entry.actions)
                    else "literal"
                ),
                "findings": problems,
            }
        )
    return result


def _compatible(one: WidgetDeclaration, other: WidgetDeclaration) -> bool:
    selected = dict(one.branches)
    return all(selected.get(group, branch) == branch for group, branch in other.branches)
