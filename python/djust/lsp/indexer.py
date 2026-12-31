"""Pure-AST workspace indexer for ``djust lsp`` (#4532).

Scans Python source files in the workspace without importing or executing any
user code, mirroring the safety posture of ``djust.checks._ast_bindings``.
Maintains live in-memory overrides for unsaved open buffers so diagnostics,
Go-to-Definition, autocomplete, and hover reflect edits immediately.
"""

from __future__ import annotations

import ast
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .protocol import file_uri_to_path, normalize_path

logger = logging.getLogger(__name__)

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "node_modules",
        "dist",
        "build",
        "target",
        "migrations",
    }
)

_VIEW_BASE_NAMES = frozenset(
    {
        "LiveView",
        "LiveComponent",
        "SimpleLiveView",
        "LiveListView",
        "LiveDetailView",
        "LiveFormView",
        "LiveCreateView",
        "LiveUpdateView",
    }
)

# Built-in mixin render-only provider keys (ADR-038).
_MIXIN_PROVIDER_KEYS: Dict[str, Tuple[str, ...]] = {
    "LiveListView": ("object_list", "page_obj", "paginator", "is_paginated", "ui"),
    "LiveDetailView": ("object", "ui"),
    "LiveFormView": ("form", "form_errors", "success_message", "error_message", "ui"),
    "LiveCreateView": ("form", "form_errors", "success_message", "error_message", "ui"),
    "LiveUpdateView": ("form", "form_errors", "success_message", "error_message", "object", "ui"),
    "FormMixin": ("form", "form_errors", "success_message", "error_message"),
    "ModelFormMixin": ("form", "form_errors", "success_message", "error_message", "object"),
    "PresenceMixin": ("presences", "presence_count"),
    "RecordLockMixin": ("record_lock", "presences", "presence_count"),
    "OfflineQueueMixin": ("offline_queue",),
    "LiveTaskMixin": ("live_tasks",),
    "TenantMixin": ("tenant",),
}

# Built-in mixin event handlers (always available when inheriting from the mixin).
_MIXIN_BUILT_IN_HANDLERS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "FormMixin": {
        "validate_field": ("field_name", "value"),
        "submit_form": (),
        "reset_form": (),
    },
    "ModelFormMixin": {
        "validate_field": ("field_name", "value"),
        "submit_form": (),
        "reset_form": (),
    },
    "LiveFormView": {
        "validate_field": ("field_name", "value"),
        "submit_form": (),
        "reset_form": (),
    },
    "LiveCreateView": {
        "validate_field": ("field_name", "value"),
        "submit_form": (),
        "reset_form": (),
    },
    "LiveUpdateView": {
        "validate_field": ("field_name", "value"),
        "submit_form": (),
        "reset_form": (),
    },
    "LiveListView": {
        "sort": ("by",),
        "filter": (),
        "search": ("q",),
        "go_to_page": ("page",),
    },
    "RecordLockMixin": {
        "take_over_lock": (),
        "set_editing_field": ("field",),
    },
    "OfflineQueueMixin": {
        "offline_replay": ("mutation_id", "event", "params", "base_version", "queued_at"),
    },
}

_EVENT_DECORATOR_NAMES = frozenset({"event_handler", "event"})
_EXTRA_DECORATOR_NAMES = frozenset(
    {
        "offline_safe",
        "debounce",
        "throttle",
        "cache",
        "permission_required",
        "optimistic",
        "background",
        "rate_limit",
        "agent_action",
    }
)


@dataclass(frozen=True)
class ParamInfo:
    name: str
    type_hint: str = "Any"
    required: bool = True
    default_repr: Optional[str] = None
    line: int = 0
    character: int = 0


@dataclass(frozen=True)
class HandlerInfo:
    name: str
    file_path: Path
    line: int  # 0-based
    character: int  # 0-based
    params: Tuple[ParamInfo, ...] = ()
    accepts_kwargs: bool = False
    is_async: bool = False
    is_decorated: bool = True
    decorators: Tuple[str, ...] = ()
    docstring: str = ""
    owner_class: str = ""

    def signature_display(self) -> str:
        parts: List[str] = []
        for p in self.params:
            seg = f"{p.name}: {p.type_hint}" if p.type_hint and p.type_hint != "Any" else p.name
            if not p.required and p.default_repr is not None:
                seg = f"{seg} = {p.default_repr}"
            parts.append(seg)
        if self.accepts_kwargs:
            parts.append("**kwargs")
        prefix = "async def " if self.is_async else "def "
        return f"{prefix}{self.name}({', '.join(parts)})"


@dataclass(frozen=True)
class StateFieldInfo:
    name: str
    kind: str  # "state" | "context" | "provider" | "attribute"
    file_path: Optional[Path] = None
    line: int = 0  # 0-based
    character: int = 0  # 0-based
    type_hint: str = ""
    default_repr: str = ""
    owner_class: str = ""


@dataclass
class ViewInfo:
    name: str
    file_path: Path
    line: int  # 0-based
    character: int  # 0-based
    bases: Tuple[str, ...] = ()
    template_name: Optional[str] = None
    template_name_line: int = 0
    template_name_col: int = 0
    inline_template: Optional[str] = None
    inline_template_line: int = 0  # 0-based line of string content start
    inline_template_col: int = 0
    exposure_policy: str = "explicit"
    handlers: Dict[str, HandlerInfo] = field(default_factory=dict)
    private_methods: Set[str] = field(default_factory=set)
    undecorated_methods: Dict[str, HandlerInfo] = field(default_factory=dict)
    state_fields: Dict[str, StateFieldInfo] = field(default_factory=dict)
    context_keys: Dict[str, StateFieldInfo] = field(default_factory=dict)
    mount_attrs: Dict[str, StateFieldInfo] = field(default_factory=dict)
    docstring: str = ""

    def all_exposed_context(self) -> Dict[str, StateFieldInfo]:
        """All statically known template context names exposed by this view."""
        out: Dict[str, StateFieldInfo] = {}
        if self.exposure_policy == "legacy":
            out.update(self.mount_attrs)
        out.update(self.state_fields)
        out.update(self.context_keys)
        return out


def _unparse_safe(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _decorator_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return ""


def _is_state_call(node: Optional[ast.AST]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _decorator_name(node.func)
    return name in ("state", "live_query", "computed")


def _extract_dict_keys_from_expr(
    node: ast.AST,
    file_path: Path,
    owner_class: str,
    out: Dict[str, StateFieldInfo],
) -> None:
    if isinstance(node, ast.Dict):
        for k_node in node.keys:
            if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                out[k_node.value] = StateFieldInfo(
                    name=k_node.value,
                    kind="context",
                    file_path=file_path,
                    line=max(0, k_node.lineno - 1),
                    character=max(0, k_node.col_offset),
                    owner_class=owner_class,
                )


def _extract_get_context_keys(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    file_path: Path,
    owner_class: str,
) -> Dict[str, StateFieldInfo]:
    keys: Dict[str, StateFieldInfo] = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Return) and node.value is not None:
            _extract_dict_keys_from_expr(node.value, file_path, owner_class, keys)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                ):
                    k = target.slice.value
                    keys[k] = StateFieldInfo(
                        name=k,
                        kind="context",
                        file_path=file_path,
                        line=max(0, target.lineno - 1),
                        character=max(0, target.col_offset),
                        owner_class=owner_class,
                    )
        elif isinstance(node, ast.Call):
            fn_name = _decorator_name(node.func)
            if fn_name == "update" and node.args:
                _extract_dict_keys_from_expr(node.args[0], file_path, owner_class, keys)
            elif fn_name == "provide_context" and len(node.args) >= 4:
                key_arg = node.args[3]
                if isinstance(key_arg, ast.Constant) and isinstance(key_arg.value, str):
                    keys[key_arg.value] = StateFieldInfo(
                        name=key_arg.value,
                        kind="provider",
                        file_path=file_path,
                        line=max(0, key_arg.lineno - 1),
                        character=max(0, key_arg.col_offset),
                        owner_class=owner_class,
                    )
    return keys


def _extract_mount_attrs(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    file_path: Path,
    owner_class: str,
) -> Dict[str, StateFieldInfo]:
    attrs: Dict[str, StateFieldInfo] = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and not target.attr.startswith("_")
                ):
                    attrs.setdefault(
                        target.attr,
                        StateFieldInfo(
                            name=target.attr,
                            kind="attribute",
                            file_path=file_path,
                            line=max(0, target.lineno - 1),
                            character=max(0, target.col_offset),
                            owner_class=owner_class,
                        ),
                    )
        elif isinstance(node, ast.AnnAssign):
            target = node.target
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and not target.attr.startswith("_")
            ):
                attrs.setdefault(
                    target.attr,
                    StateFieldInfo(
                        name=target.attr,
                        kind="attribute",
                        file_path=file_path,
                        line=max(0, target.lineno - 1),
                        character=max(0, target.col_offset),
                        type_hint=_unparse_safe(node.annotation),
                        owner_class=owner_class,
                    ),
                )
    return attrs


def _extract_handler_params(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
) -> Tuple[Tuple[ParamInfo, ...], bool]:
    args = func.args
    pos_args = list(args.posonlyargs) + list(args.args)
    if pos_args and pos_args[0].arg in ("self", "cls"):
        pos_args = pos_args[1:]

    num_pos = len(pos_args)
    num_defaults = len(args.defaults)
    first_default_idx = num_pos - num_defaults

    params: List[ParamInfo] = []
    for idx, arg in enumerate(pos_args):
        has_default = idx >= first_default_idx
        default_node = args.defaults[idx - first_default_idx] if has_default else None
        params.append(
            ParamInfo(
                name=arg.arg,
                type_hint=_unparse_safe(arg.annotation) or "Any",
                required=not has_default,
                default_repr=_unparse_safe(default_node) if has_default else None,
                line=max(0, arg.lineno - 1),
                character=max(0, arg.col_offset),
            )
        )

    for kw_arg, kw_default in zip(args.kwonlyargs, args.kw_defaults):
        has_default = kw_default is not None
        params.append(
            ParamInfo(
                name=kw_arg.arg,
                type_hint=_unparse_safe(kw_arg.annotation) or "Any",
                required=not has_default,
                default_repr=_unparse_safe(kw_default) if has_default else None,
                line=max(0, kw_arg.lineno - 1),
                character=max(0, kw_arg.col_offset),
            )
        )

    return tuple(params), args.kwarg is not None


def _inline_string_start(source_lines: List[str], value_node: ast.Constant) -> Tuple[int, int]:
    """Compute the 0-based (line, col) where the inner text of a Python string literal starts."""
    start_line = max(0, value_node.lineno - 1)
    start_col = max(0, value_node.col_offset)
    if start_line >= len(source_lines):
        return start_line, start_col
    raw_line = source_lines[start_line][start_col:]
    idx = 0
    while idx < len(raw_line) and raw_line[idx] in "rRbBuUfF":
        idx += 1
    if raw_line[idx : idx + 3] in ('"""', "'''"):
        return start_line, start_col + idx + 3
    if idx < len(raw_line) and raw_line[idx] in ('"', "'"):
        return start_line, start_col + idx + 1
    return start_line, start_col


def parse_python_file(file_path: Path, source: str) -> List[ViewInfo]:
    """Parse one Python source file and extract candidate LiveView/LiveComponent classes."""
    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError:
        return []

    source_lines = source.splitlines()
    classes: List[ViewInfo] = []

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = tuple(b for b in (_base_name(expr) for expr in node.bases) if b)
        if not bases:
            continue

        view = ViewInfo(
            name=node.name,
            file_path=file_path,
            line=max(0, node.lineno - 1),
            character=max(0, node.col_offset),
            bases=bases,
            docstring=ast.get_docstring(node) or "",
        )

        # Seed provider keys & built-in handlers from direct base names.
        for base in bases:
            for key in _MIXIN_PROVIDER_KEYS.get(base, ()):
                view.context_keys.setdefault(
                    key,
                    StateFieldInfo(name=key, kind="provider", owner_class=base),
                )
            for h_name, h_params in _MIXIN_BUILT_IN_HANDLERS.get(base, {}).items():
                view.handlers.setdefault(
                    h_name,
                    HandlerInfo(
                        name=h_name,
                        file_path=file_path,
                        line=view.line,
                        character=view.character,
                        params=tuple(
                            ParamInfo(name=p, type_hint="Any", required=False) for p in h_params
                        ),
                        accepts_kwargs=True,
                        is_decorated=True,
                        decorators=("event_handler",),
                        owner_class=base,
                    ),
                )

        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    attr_name = target.id
                    if (
                        attr_name == "template_name"
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    ):
                        view.template_name = stmt.value.value
                        view.template_name_line = max(0, stmt.value.lineno - 1)
                        view.template_name_col = max(0, stmt.value.col_offset)
                    elif (
                        attr_name == "template"
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    ):
                        view.inline_template = stmt.value.value
                        t_line, t_col = _inline_string_start(source_lines, stmt.value)
                        view.inline_template_line = t_line
                        view.inline_template_col = t_col
                    elif (
                        attr_name == "exposure_policy"
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    ):
                        view.exposure_policy = stmt.value.value
                    elif _is_state_call(stmt.value):
                        default_repr = ""
                        if isinstance(stmt.value, ast.Call) and stmt.value.args:
                            default_repr = _unparse_safe(stmt.value.args[0])
                        view.state_fields[attr_name] = StateFieldInfo(
                            name=attr_name,
                            kind="state",
                            file_path=file_path,
                            line=max(0, target.lineno - 1),
                            character=max(0, target.col_offset),
                            default_repr=default_repr,
                            owner_class=node.name,
                        )
                    elif not attr_name.startswith("_") and attr_name not in (
                        "model",
                        "fields",
                        "form_class",
                        "queryset",
                        "presence_key",
                        "room_clock",
                        "record_lock_mode",
                        "allow_lock_takeover",
                        "login_required",
                        "permission_required",
                        "success_url",
                        "cancel_url",
                        "title",
                        "saved_message",
                        "submit_label",
                        "tick_every",
                        "offline_safe_events",
                    ):
                        view.mount_attrs[attr_name] = StateFieldInfo(
                            name=attr_name,
                            kind="attribute",
                            file_path=file_path,
                            line=max(0, target.lineno - 1),
                            character=max(0, target.col_offset),
                            default_repr=_unparse_safe(stmt.value),
                            owner_class=node.name,
                        )
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                attr_name = stmt.target.id
                type_hint = _unparse_safe(stmt.annotation)
                if _is_state_call(stmt.value):
                    default_repr = ""
                    if isinstance(stmt.value, ast.Call) and stmt.value.args:
                        default_repr = _unparse_safe(stmt.value.args[0])
                    view.state_fields[attr_name] = StateFieldInfo(
                        name=attr_name,
                        kind="state",
                        file_path=file_path,
                        line=max(0, stmt.target.lineno - 1),
                        character=max(0, stmt.target.col_offset),
                        type_hint=type_hint,
                        default_repr=default_repr,
                        owner_class=node.name,
                    )
                elif not attr_name.startswith("_"):
                    view.mount_attrs[attr_name] = StateFieldInfo(
                        name=attr_name,
                        kind="attribute",
                        file_path=file_path,
                        line=max(0, stmt.target.lineno - 1),
                        character=max(0, stmt.target.col_offset),
                        type_hint=type_hint,
                        default_repr=_unparse_safe(stmt.value),
                        owner_class=node.name,
                    )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fname = stmt.name
                if fname == "get_context_data":
                    view.context_keys.update(_extract_get_context_keys(stmt, file_path, node.name))
                elif fname == "mount":
                    view.mount_attrs.update(_extract_mount_attrs(stmt, file_path, node.name))

                dec_names = tuple(_decorator_name(d) for d in stmt.decorator_list)
                is_event = any(d in _EVENT_DECORATOR_NAMES for d in dec_names)
                params, accepts_kwargs = _extract_handler_params(stmt)
                info = HandlerInfo(
                    name=fname,
                    file_path=file_path,
                    line=max(0, stmt.lineno - 1),
                    character=max(
                        0, stmt.col_offset + (10 if isinstance(stmt, ast.AsyncFunctionDef) else 4)
                    ),
                    params=params,
                    accepts_kwargs=accepts_kwargs,
                    is_async=isinstance(stmt, ast.AsyncFunctionDef),
                    is_decorated=is_event,
                    decorators=tuple(
                        d
                        for d in dec_names
                        if d in _EVENT_DECORATOR_NAMES or d in _EXTRA_DECORATOR_NAMES
                    ),
                    docstring=ast.get_docstring(stmt) or "",
                    owner_class=node.name,
                )
                if is_event:
                    view.handlers[fname] = info
                elif fname.startswith("_"):
                    view.private_methods.add(fname)
                else:
                    view.undecorated_methods[fname] = info

        classes.append(view)

    return classes


class WorkspaceIndex:
    """In-memory AST index of LiveViews, LiveComponents, and templates in a workspace."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root: Optional[Path] = root.resolve() if root is not None else None
        # normalized path -> raw parsed classes in that file
        self._file_classes: Dict[str, List[ViewInfo]] = {}
        # normalized path -> live open text override
        self._open_buffers: Dict[str, str] = {}
        # all template files discovered in workspace (normalized path -> Path)
        self._templates: Dict[str, Path] = {}
        # resolved liveview/component classes (class name -> list of ViewInfo)
        self._views_by_name: Dict[str, List[ViewInfo]] = {}
        self._views_by_file: Dict[str, List[ViewInfo]] = {}

    def scan_workspace(self, root: Optional[Path] = None) -> None:
        if root is not None:
            self.root = root.resolve()
        if self.root is None or not self.root.is_dir():
            return

        self._file_classes.clear()
        self._templates.clear()

        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
            base = Path(dirpath)
            for fname in filenames:
                fpath = base / fname
                if fname.endswith(".py"):
                    self._index_python_path(fpath)
                elif fname.endswith((".html", ".htm")):
                    self._templates[normalize_path(fpath)] = fpath

        self._rebuild_resolved_views()

    def _index_python_path(self, fpath: Path, source: Optional[str] = None) -> None:
        norm = normalize_path(fpath)
        if source is None:
            if norm in self._open_buffers:
                source = self._open_buffers[norm]
            else:
                try:
                    source = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    self._file_classes.pop(norm, None)
                    return
        parsed = parse_python_file(fpath, source)
        if parsed:
            self._file_classes[norm] = parsed
        else:
            self._file_classes.pop(norm, None)

    def update_document(self, uri: str, text: str) -> Optional[Path]:
        path = file_uri_to_path(uri)
        if path is None:
            return None
        norm = normalize_path(path)
        self._open_buffers[norm] = text
        if path.suffix == ".py":
            self._index_python_path(path, source=text)
            self._rebuild_resolved_views()
        elif path.suffix in (".html", ".htm"):
            self._templates[norm] = path
        return path

    def close_document(self, uri: str) -> None:
        path = file_uri_to_path(uri)
        if path is None:
            return
        norm = normalize_path(path)
        self._open_buffers.pop(norm, None)
        if path.suffix == ".py":
            if path.is_file():
                self._index_python_path(path)
            else:
                self._file_classes.pop(norm, None)
            self._rebuild_resolved_views()

    def get_document_text(self, path: Path) -> Optional[str]:
        norm = normalize_path(path)
        if norm in self._open_buffers:
            return self._open_buffers[norm]
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def _rebuild_resolved_views(self) -> None:
        raw_by_name: Dict[str, List[ViewInfo]] = {}
        for cls_list in self._file_classes.values():
            for cls in cls_list:
                raw_by_name.setdefault(cls.name, []).append(cls)

        # Determine which classes transitively inherit from a djust LiveView/LiveComponent base.
        live_names: Set[str] = set(_VIEW_BASE_NAMES)
        changed = True
        while changed:
            changed = False
            for name, variants in raw_by_name.items():
                if name in live_names:
                    continue
                if any(b in live_names for v in variants for b in v.bases):
                    live_names.add(name)
                    changed = True

        self._views_by_name.clear()
        self._views_by_file.clear()

        def _merge_bases(view: ViewInfo, seen: Set[str]) -> ViewInfo:
            if view.name in seen:
                return view
            seen.add(view.name)
            merged_handlers: Dict[str, HandlerInfo] = {}
            merged_undecorated: Dict[str, HandlerInfo] = {}
            merged_state: Dict[str, StateFieldInfo] = {}
            merged_context: Dict[str, StateFieldInfo] = {}
            merged_mount: Dict[str, StateFieldInfo] = {}
            merged_private: Set[str] = set()
            policy = view.exposure_policy

            for base_name in reversed(view.bases):
                parent_list = raw_by_name.get(base_name)
                if parent_list:
                    parent = _merge_bases(parent_list[0], seen)
                    merged_handlers.update(parent.handlers)
                    merged_undecorated.update(parent.undecorated_methods)
                    merged_state.update(parent.state_fields)
                    merged_context.update(parent.context_keys)
                    merged_mount.update(parent.mount_attrs)
                    merged_private.update(parent.private_methods)
                    if policy == "explicit" and parent.exposure_policy == "legacy":
                        policy = "legacy"

            merged_handlers.update(view.handlers)
            merged_undecorated.update(view.undecorated_methods)
            merged_state.update(view.state_fields)
            merged_context.update(view.context_keys)
            merged_mount.update(view.mount_attrs)
            merged_private.update(view.private_methods)

            return ViewInfo(
                name=view.name,
                file_path=view.file_path,
                line=view.line,
                character=view.character,
                bases=view.bases,
                template_name=view.template_name,
                template_name_line=view.template_name_line,
                template_name_col=view.template_name_col,
                inline_template=view.inline_template,
                inline_template_line=view.inline_template_line,
                inline_template_col=view.inline_template_col,
                exposure_policy=policy,
                handlers=merged_handlers,
                private_methods=merged_private,
                undecorated_methods=merged_undecorated,
                state_fields=merged_state,
                context_keys=merged_context,
                mount_attrs=merged_mount,
                docstring=view.docstring,
            )

        for norm, cls_list in self._file_classes.items():
            resolved_in_file: List[ViewInfo] = []
            for cls in cls_list:
                if cls.name not in live_names:
                    continue
                resolved = _merge_bases(cls, set())
                resolved_in_file.append(resolved)
                self._views_by_name.setdefault(resolved.name, []).append(resolved)
            if resolved_in_file:
                self._views_by_file[norm] = resolved_in_file

    def views_in_file(self, path: Path) -> List[ViewInfo]:
        return list(self._views_by_file.get(normalize_path(path), ()))

    def all_views(self) -> List[ViewInfo]:
        out: List[ViewInfo] = []
        for views in self._views_by_file.values():
            out.extend(views)
        return out

    def views_for_template(self, template_path: Path, template_text: str = "") -> List[ViewInfo]:
        """Find owning LiveView/LiveComponent class(es) for ``template_path``."""
        import re

        # 1. Explicit template pragma: {# djust-view: MyView #} or <!-- djust-view: MyView -->
        pragma_match = re.search(
            r"(?:\{#|<!--)\s*djust-view:\s*([A-Za-z_][\w.]*)\s*(?:#\}|-->)",
            template_text,
        )
        if pragma_match:
            target = pragma_match.group(1).rsplit(".", 1)[-1]
            if target in self._views_by_name:
                return list(self._views_by_name[target])

        # 2. Match template_name suffix (e.g. "orders/detail.html")
        posix_path = template_path.resolve().as_posix()
        matched: List[ViewInfo] = []
        for view in self.all_views():
            if not view.template_name:
                continue
            rel = view.template_name.lstrip("/")
            if posix_path.endswith("/" + rel) or posix_path == rel:
                matched.append(view)
        if matched:
            return matched

        # 3. dj-view="app.views.MyView" attribute inside HTML
        dj_view_match = re.search(r"""dj-view\s*=\s*["']([A-Za-z_][\w.]*)["']""", template_text)
        if dj_view_match:
            target = dj_view_match.group(1).rsplit(".", 1)[-1]
            if target in self._views_by_name:
                return list(self._views_by_name[target])

        return []

    def resolve_template_path(self, template_name: str) -> Optional[Path]:
        """Resolve a ``template_name`` string to a concrete file in the workspace."""
        rel = template_name.lstrip("/")
        for path in self._templates.values():
            posix = path.resolve().as_posix()
            if posix.endswith("/" + rel) or posix == rel:
                return path
        if self.root is not None:
            candidate = self.root / rel
            if candidate.is_file():
                return candidate
        return None

    def templates_for_python_file(self, py_path: Path) -> List[Path]:
        """Templates owned by any view defined in ``py_path``."""
        out: List[Path] = []
        seen: Set[str] = set()
        for view in self.views_in_file(py_path):
            if view.template_name:
                resolved = self.resolve_template_path(view.template_name)
                if resolved is not None:
                    norm = normalize_path(resolved)
                    if norm not in seen:
                        seen.add(norm)
                        out.append(resolved)
        return out
