"""Pure-AST workspace indexer for ``djust lsp`` (#4532).

Scans Python source files in the workspace without importing or executing any
user code, mirroring the safety posture of ``djust.checks._ast_bindings``.
Maintains live in-memory overrides for unsaved open buffers so diagnostics,
Go-to-Definition, autocomplete, and hover reflect edits immediately.
"""

from __future__ import annotations

import ast
import inspect
import logging
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Set, Tuple, Union

from djust.checks._ast_bindings import _dotted_parts, import_bindings

from .framework import FrameworkClass, FrameworkHandler, framework_class, processor_names
from .protocol import file_uri_to_path, normalize_path, split_lines, utf16_length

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

_EVENT_DECORATOR_NAMES = frozenset({"event_handler", "event", "action"})
_EXTRA_DECORATOR_NAMES = frozenset(
    {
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
    #: Dotted import target of each base, or "" for a class of this file or an
    #: import the parser cannot place.
    base_targets: Tuple[str, ...] = ()
    #: The view can have context names, or handlers, that the parser cannot see
    #: (a base from another package, a context built at run time).
    open_context: bool = False
    open_handlers: bool = False
    template_name: Optional[str] = None
    template_name_line: int = 0
    template_name_col: int = 0
    inline_template: Optional[str] = None
    inline_template_line: int = 0  # 0-based line of string content start
    inline_template_col: int = 0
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
    return name in ("state", "live_query")


def _own_nodes(func: ast.AST) -> List[ast.AST]:
    """Every node of ``func`` but those inside a nested function or class."""
    found: List[ast.AST] = []
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))
    return found


class _ContextReader:
    """The names ``get_context_data()`` supplies, and whether it can supply others.

    Follows dict displays, ``dict()``, ``super().get_context_data(x=...)``,
    ``update()``, ``|``, item assignment, ``setdefault()`` and the same class's
    helper methods. Anything else that adds names sets ``dynamic``.
    """

    def __init__(self, cls: Union[ast.ClassDef, ast.Module], file_path: Path) -> None:
        self.owner_class = getattr(cls, "name", "")
        self.file_path = file_path
        self.methods = {
            stmt.name: stmt
            for stmt in cls.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.keys: Dict[str, StateFieldInfo] = {}
        self.dynamic = False
        self._read: Set[str] = set()

    def _add(self, name: str, node: ast.AST, kind: str = "context") -> None:
        self.keys.setdefault(
            name,
            StateFieldInfo(
                name=name,
                kind=kind,
                file_path=self.file_path,
                line=max(0, getattr(node, "lineno", 1) - 1),
                character=max(0, getattr(node, "col_offset", 0)),
                owner_class=self.owner_class,
            ),
        )

    def _add_key(self, key: Optional[ast.expr]) -> None:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            self._add(key.value, key)
        else:
            self.dynamic = True

    def method(self, name: str) -> None:
        func = self.methods.get(name)
        if func is None:
            self.dynamic = True
            return
        if name in self._read:
            return
        self._read.add(name)
        nodes = _own_nodes(func)
        contexts = self._context_variables(nodes)
        for node in nodes:
            if isinstance(node, ast.Return) and node.value is not None:
                self._mapping(node.value, contexts)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in contexts
                    ):
                        self._add_key(target.slice)
                    elif (
                        isinstance(target, ast.Name)
                        and target.id in contexts
                        and node.value is not None
                    ):
                        self._mapping(node.value, contexts)
            elif isinstance(node, ast.Call):
                self._call_statement(node, contexts)

    def _context_variables(self, nodes: List[ast.AST]) -> Set[str]:
        """Local names whose contents reach the returned context."""
        found = {
            name.id
            for node in nodes
            if isinstance(node, ast.Return) and node.value is not None
            for name in ast.walk(node.value)
            if isinstance(name, ast.Name) and self._is_mapping_position(node.value, name)
        }
        grown = True
        while grown:
            before = len(found)
            for node in nodes:
                value: Optional[ast.expr] = None
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(isinstance(t, ast.Name) and t.id in found for t in targets):
                        value = node.value
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in found
                    and node.args
                ):
                    value = node.args[0]
                if value is not None:
                    found.update(
                        n.id
                        for n in ast.walk(value)
                        if isinstance(n, ast.Name) and self._is_mapping_position(value, n)
                    )
            grown = len(found) > before
        return found - {"self", "cls", "kwargs"}

    @staticmethod
    def _is_mapping_position(value: ast.expr, name: ast.Name) -> bool:
        """Whether ``name`` stands for a whole mapping in ``value``, not for one item of it."""
        stack: List[ast.expr] = [value]
        while stack:
            node = stack.pop()
            if node is name:
                return True
            if isinstance(node, ast.Dict):
                stack += [v for k, v in zip(node.keys, node.values) if k is None]
            elif isinstance(node, ast.BinOp):
                stack += [node.left, node.right]
            elif isinstance(node, ast.IfExp):
                stack += [node.body, node.orelse]
            elif isinstance(node, ast.BoolOp):
                stack += node.values
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "dict":
                    stack += node.args
                stack += [k.value for k in node.keywords if k.arg is None]
        return False

    def _mapping(self, value: ast.expr, contexts: Set[str]) -> None:
        """Read the names a mapping expression supplies."""
        if isinstance(value, ast.Dict):
            for key, item in zip(value.keys, value.values):
                if key is None:
                    self._mapping(item, contexts)
                else:
                    self._add_key(key)
        elif isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
            self._mapping(value.left, contexts)
            self._mapping(value.right, contexts)
        elif isinstance(value, ast.IfExp):
            self._mapping(value.body, contexts)
            self._mapping(value.orelse, contexts)
        elif isinstance(value, ast.BoolOp):
            for part in value.values:
                self._mapping(part, contexts)
        elif isinstance(value, ast.Name):
            # A variable's own assignments are read where they stand.
            if value.id not in contexts and value.id != "kwargs":
                self.dynamic = True
        elif isinstance(value, ast.Call):
            self._mapping_call(value, contexts)
        elif not (isinstance(value, ast.Constant) and value.value is None):
            self.dynamic = True

    def _mapping_call(self, call: ast.Call, contexts: Set[str]) -> None:
        func = call.func
        if isinstance(func, ast.Name) and func.id == "dict":
            for arg in call.args:
                self._mapping(arg, contexts)
        elif isinstance(func, ast.Name) and not self.owner_class and func.id in self.methods:
            self.method(func.id)  # a helper in a context processor's module
            return
        elif isinstance(func, ast.Attribute):
            receiver = func.value
            if func.attr == "get_context_data":
                pass  # the bases' own names are merged with this class's
            elif func.attr == "copy" and not call.args:
                self._mapping(receiver, contexts)
                return
            elif isinstance(receiver, ast.Name) and receiver.id == "self":
                self.method(func.attr)
                return
            else:
                self.dynamic = True
                return
        else:
            self.dynamic = True
            return
        for keyword in call.keywords:
            if keyword.arg is None:
                self._mapping(keyword.value, contexts)
            else:
                self._add(keyword.arg, keyword)

    def _call_statement(self, call: ast.Call, contexts: Set[str]) -> None:
        """``context.update(...)``, ``context.setdefault("x", ...)``, ``helper(context)``."""
        func = call.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in contexts
        ):
            if func.attr == "update":
                for arg in call.args:
                    self._mapping(arg, contexts)
                for keyword in call.keywords:
                    if keyword.arg is None:
                        self._mapping(keyword.value, contexts)
                    else:
                        self._add(keyword.arg, keyword)
            elif func.attr == "setdefault" and call.args:
                self._add_key(call.args[0])
            return
        if isinstance(func, ast.Name) and func.id in _PURE_BUILTINS:
            return
        if any(isinstance(arg, ast.Name) and arg.id in contexts for arg in call.args):
            self.dynamic = True  # handed to code that may add to it


_PURE_BUILTINS = frozenset({"dict", "len", "list", "sorted", "set", "print", "bool", "str", "repr"})


def _renders(call: Optional[ast.AST]) -> bool:
    """Whether a ``state(...)`` declaration reaches the template."""
    return not (
        isinstance(call, ast.Call)
        and any(
            k.arg == "render" and isinstance(k.value, ast.Constant) and k.value.value is False
            for k in call.keywords
        )
    )


def _is_component_declaration(value: Optional[ast.AST]) -> bool:
    """``menu = DropdownMenu(...)``: a class-level instance, which may be a component."""
    if not isinstance(value, ast.Call):
        return False
    return any(part[:1].isupper() for part in _dotted_parts(value.func) or [])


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


def _use_utf16_columns(tree: ast.AST, source_lines: List[str]) -> None:
    """Rewrite the tree's UTF-8 byte columns to the UTF-16 units LSP counts in."""
    encoded: Dict[int, bytes] = {}
    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", None)
        column = getattr(node, "col_offset", 0)
        if not lineno or not column or lineno > len(source_lines):
            continue
        raw = encoded.setdefault(lineno, source_lines[lineno - 1].encode("utf-8"))
        node.col_offset = utf16_length(  # type: ignore[attr-defined]
            raw[:column].decode("utf-8", errors="replace")
        )


def _base_target(expr: ast.expr, bindings: Mapping[str, object]) -> str:
    """Dotted path of a base class the file imports, or ``""``."""
    if isinstance(expr, ast.Subscript):
        expr = expr.value
    parts = _dotted_parts(expr)
    if not parts:
        return ""
    bound = bindings.get(parts[0])
    return ".".join([bound, *parts[1:]]) if isinstance(bound, str) else ""


def _framework_view(info: FrameworkClass, name: str) -> ViewInfo:
    """A djust base as the merge sees it."""
    handlers = {n: _framework_handler(n, h) for n, h in info.handlers.items()}
    return ViewInfo(
        name=name,
        file_path=Path(),
        line=0,
        character=0,
        handlers=handlers,
        context_keys={
            key: StateFieldInfo(name=key, kind="provider", owner_class=name)
            for key in info.context_names
        },
    )


def _framework_handler(name: str, handler: FrameworkHandler) -> HandlerInfo:
    signature = inspect.signature(handler.function)
    params: List[ParamInfo] = []
    accepts_kwargs = False
    for param in list(signature.parameters.values())[1:]:
        if param.kind is param.VAR_KEYWORD:
            accepts_kwargs = True
        elif param.kind is not param.VAR_POSITIONAL:
            hint = param.annotation
            params.append(
                ParamInfo(
                    name=param.name,
                    type_hint=(
                        "Any"
                        if hint is param.empty
                        else hint
                        if isinstance(hint, str)
                        else getattr(hint, "__name__", str(hint))
                    ),
                    required=param.default is param.empty,
                    default_repr=None if param.default is param.empty else repr(param.default),
                )
            )
    return HandlerInfo(
        name=name,
        file_path=handler.file_path,
        line=handler.line,
        character=0,
        params=tuple(params),
        accepts_kwargs=accepts_kwargs,
        is_async=inspect.iscoroutinefunction(handler.function),
        decorators=("event_handler",),
        docstring=inspect.getdoc(handler.function) or "",
        owner_class=handler.owner_class,
    )


def parse_python_file(file_path: Path, source: str) -> List[ViewInfo]:
    """Parse one Python source file and extract candidate LiveView/LiveComponent classes."""
    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError:
        return []

    source_lines = split_lines(source)
    if not source.isascii():
        _use_utf16_columns(tree, source_lines)
    bindings = import_bindings(tree)
    classes: List[ViewInfo] = []

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        named_bases = [(expr, _base_name(expr)) for expr in node.bases]
        named_bases = [(expr, name) for expr, name in named_bases if name]
        bases = tuple(name for _expr, name in named_bases)

        view = ViewInfo(
            name=node.name,
            file_path=file_path,
            line=max(0, node.lineno - 1),
            character=max(0, node.col_offset),
            bases=bases,
            base_targets=tuple(_base_target(expr, bindings) for expr, _name in named_bases),
            docstring=ast.get_docstring(node) or "",
        )

        context = _ContextReader(node, file_path)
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
                    elif _is_state_call(stmt.value) and _renders(stmt.value):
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
                    elif _is_component_declaration(stmt.value):
                        view.context_keys[attr_name] = StateFieldInfo(
                            name=attr_name,
                            kind="component",
                            file_path=file_path,
                            line=max(0, target.lineno - 1),
                            character=max(0, target.col_offset),
                            default_repr=_unparse_safe(stmt.value),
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
                if _is_state_call(stmt.value) and _renders(stmt.value):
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
            elif isinstance(stmt, ast.ClassDef) and stmt.name == "State":
                # A component's fields: its template reads them by name.
                for item in stmt.body:
                    names = item.targets if isinstance(item, ast.Assign) else []
                    if isinstance(item, ast.AnnAssign):
                        names = [item.target]
                    for field_name in names:
                        if isinstance(field_name, ast.Name):
                            view.state_fields[field_name.id] = StateFieldInfo(
                                name=field_name.id,
                                kind="state",
                                file_path=file_path,
                                line=max(0, field_name.lineno - 1),
                                character=max(0, field_name.col_offset),
                                owner_class=node.name,
                            )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fname = stmt.name
                if fname == "get_context_data":
                    context.method(fname)
                    view.context_keys.update(context.keys)
                    view.open_context = context.dynamic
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
                if "action" in dec_names:
                    view.context_keys[fname] = StateFieldInfo(
                        name=fname,
                        kind="provider",
                        file_path=file_path,
                        line=info.line,
                        character=info.character,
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


#: Bases that add neither context names nor handlers.
_PLAIN_BASES = frozenset({"object", "ABC", "Generic", "Protocol"})


@dataclass(frozen=True)
class _TemplateGlobals:
    """What a settings file says about names every template gets."""

    processors: Tuple[str, ...]
    names: frozenset[str]
    dynamic: bool


def _template_globals(source: str) -> Optional[_TemplateGlobals]:
    """Read ``context_processors`` lists and ``DJUST_TEMPLATE_GLOBALS`` from a file, if any."""
    if "context_processors" not in source and "DJUST_TEMPLATE_GLOBALS" not in source:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    processors: List[str] = []
    names: Set[str] = set()
    dynamic = False
    found = False

    def _strings(node: Optional[ast.expr]) -> List[str]:
        nonlocal dynamic
        if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            dynamic = True
            return []
        values = [e.value for e in node.elts if isinstance(e, ast.Constant)]
        dynamic |= len(values) != len(node.elts)
        return [v for v in values if isinstance(v, str)]

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "context_processors":
                    found = True
                    processors += _strings(value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "DJUST_TEMPLATE_GLOBALS" for t in targets):
                found = True
                names.update(_strings(node.value))
    return _TemplateGlobals(tuple(processors), frozenset(names), dynamic) if found else None


def _is_template_path(posix_path: str, name: str) -> bool:
    """Whether the file at ``posix_path`` is the one Django finds as ``name``.

    Below a ``templates`` directory the whole path counts: ``tests/index.html``
    is not ``index.html``.
    """
    if "/templates/" in posix_path:
        return posix_path.endswith("/templates/" + name)
    return posix_path == name or posix_path.endswith("/" + name)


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
        # normalized path -> what that file says about names every template gets
        self._file_globals: Dict[str, _TemplateGlobals] = {}
        self._global_names: Optional[Tuple[frozenset[str], bool]] = None

    def scan_workspace(self, root: Optional[Path] = None) -> None:
        if root is not None:
            self.root = root.resolve()
        if self.root is None or not self.root.is_dir():
            return

        self._file_classes.clear()
        self._file_globals.clear()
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
        self._global_names = None
        found = _template_globals(source)
        if found is not None:
            self._file_globals[norm] = found
        else:
            self._file_globals.pop(norm, None)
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

    def _module_file(self, module: str) -> Optional[Path]:
        """The file of a dotted module, in the workspace or installed beside djust.

        Looked up by path: finding it through the import system would run the
        code of the packages above it.
        """
        if self.root is None or not module:
            return None
        rel = Path(*module.split("."))
        tops = {self.root, self.root / "src", *(Path(p).parent for p in self._settings_roots())}
        for top in [*sorted(tops), *(Path(entry) for entry in sys.path if entry)]:
            for candidate in (top / rel.with_suffix(".py"), top / rel / "__init__.py"):
                if candidate.is_file():
                    return candidate
        return None

    def _settings_roots(self) -> List[str]:
        """Package directories of the settings files: modules next to them are importable."""
        return [str(Path(norm).parent) for norm in self._file_globals]

    def template_global_names(self) -> Tuple[frozenset[str], bool]:
        """Names context processors and ``DJUST_TEMPLATE_GLOBALS`` give every template.

        The second value is True when a processor can supply names that cannot be read.
        """
        if self._global_names is not None:
            return self._global_names
        names: Set[str] = set()
        unreadable = False
        for found in list(self._file_globals.values()):
            names.update(found.names)
            unreadable |= found.dynamic
            for path in found.processors:
                known = processor_names(path)
                if known is not None:
                    names.update(known)
                    continue
                module, _, function = path.rpartition(".")
                source_path = self._module_file(module)
                source = self.get_document_text(source_path) if source_path else None
                try:
                    tree = ast.parse(source) if source is not None else None
                except SyntaxError:
                    tree = None
                if source_path is None or tree is None:
                    unreadable = True
                    continue
                reader = _ContextReader(tree, source_path)
                reader.method(function)
                names.update(reader.keys)
                unreadable |= reader.dynamic
        self._global_names = (frozenset(names), unreadable)
        return self._global_names

    def _rebuild_resolved_views(self) -> None:
        raw_by_name: Dict[str, List[ViewInfo]] = {}
        for cls_list in self._file_classes.values():
            for cls in cls_list:
                raw_by_name.setdefault(cls.name, []).append(cls)

        def _workspace_base(view: ViewInfo, name: str, target: str) -> Optional[ViewInfo]:
            """The workspace class a base refers to: same file, the imported module, or the only one."""
            variants = raw_by_name.get(name, [])
            if not target:
                same_file = [v for v in variants if v.file_path == view.file_path and v is not view]
                if same_file:
                    return same_file[0]
            else:
                tail = "/" + "/".join(target.split(".")[:-1])
                placed = [
                    v
                    for v in variants
                    if v.file_path.as_posix().endswith((tail + ".py", tail + "/__init__.py"))
                ]
                if placed:
                    return placed[0]
            others = [v for v in variants if v is not view]
            return others[0] if len(others) == 1 else None

        self._views_by_name.clear()
        self._views_by_file.clear()
        memo: Dict[int, Tuple[ViewInfo, bool]] = {}

        def _resolve(view: ViewInfo, above: Tuple[int, ...]) -> Tuple[ViewInfo, bool]:
            """``view`` with everything it inherits, and whether it is a djust view."""
            if id(view) in memo:
                return memo[id(view)]
            parents: List[ViewInfo] = []
            is_view = False
            unknown_base = False
            targets = view.base_targets or ("",) * len(view.bases)
            for base_name, target in zip(view.bases, targets):
                if target.split(".", 1)[0] == "djust":
                    info = framework_class(target)
                    if info is None:
                        unknown_base = True
                    else:
                        is_view |= info.is_view
                        parents.append(_framework_view(info, base_name))
                    continue
                base = _workspace_base(view, base_name, target)
                if base is not None and id(base) not in above and base is not view:
                    parent, parent_is_view = _resolve(base, (*above, id(view)))
                    is_view |= parent_is_view
                    parents.append(parent)
                elif target.split(".", 1)[0] != "django" and base_name not in _PLAIN_BASES:
                    unknown_base = True

            merged = replace(
                view,
                open_context=view.open_context or unknown_base,
                open_handlers=view.open_handlers or unknown_base,
                handlers={},
                private_methods=set(),
                undecorated_methods={},
                state_fields={},
                context_keys={},
                mount_attrs={},
            )
            for source in [*reversed(parents), view]:
                merged.open_context |= source.open_context
                merged.open_handlers |= source.open_handlers
                if merged.template_name is None and merged.inline_template is None:
                    merged.template_name = source.template_name
                for name in source.undecorated_methods:
                    merged.handlers.pop(name, None)
                for name in source.handlers:
                    merged.undecorated_methods.pop(name, None)
                merged.handlers.update(source.handlers)
                merged.undecorated_methods.update(source.undecorated_methods)
                merged.state_fields.update(source.state_fields)
                merged.context_keys.update(source.context_keys)
                merged.mount_attrs.update(source.mount_attrs)
                merged.private_methods.update(source.private_methods)
            memo[id(view)] = (merged, is_view)
            return merged, is_view

        for norm, cls_list in self._file_classes.items():
            resolved_in_file: List[ViewInfo] = []
            for cls in cls_list:
                resolved, is_view = _resolve(cls, ())
                if not is_view:
                    continue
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
            if _is_template_path(posix_path, view.template_name.lstrip("/")):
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
            if _is_template_path(path.resolve().as_posix(), rel):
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
