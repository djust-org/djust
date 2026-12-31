"""Static diagnostics, Go-to-Definition, autocomplete, hover & quick-fixes for ``djust lsp`` (#4532).

Wraps djust's canonical directive/wire-type registries from
``djust._template_bindings`` and template variable rules from
``djust.management.commands.djust_typecheck``.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from djust._template_bindings import (
    DIRECTIVES,
    EVENT_NAME,
    ROUTING_KEYS,
    STRICT_HINT_TYPES,
)
from djust.checks.utils import _blank_template_comments, _strip_verbatim_blocks
from djust.management.commands.djust_typecheck import (
    _ALWAYS_AVAILABLE,
    _DOTTED_ROOT_RE,
    _IF_LITERAL_RE,
    _TAG_RE,
    _VAR_RE,
)

from .indexer import HandlerInfo, ParamInfo, ViewInfo, WorkspaceIndex
from .protocol import (
    CodeAction,
    CompletionItem,
    CompletionItemKind,
    Diagnostic,
    DiagnosticSeverity,
    Hover,
    InsertTextFormat,
    Location,
    Position,
    Range,
    TextEdit,
    file_uri_to_path,
    path_to_file_uri,
)

# Extra non-event djust template directives for autocomplete & hover.
EXTRA_DIRECTIVES: Dict[str, Tuple[str, str]] = {
    "dj-root": ("dj-root", "Marks the root container managed by a djust LiveView."),
    "dj-view": ('dj-view="$1"', "Dotted path of the LiveView class mounted in this container."),
    "dj-id": ('dj-id="$1"', "Stable VDOM element identifier for morph patching."),
    "dj-key": ('dj-key="$1"', "Stable key for efficient keyed list diffing inside `{% for %}`."),
    "dj-model": ('dj-model="$1"', "Two-way binds an input element to a LiveView state attribute."),
    "dj-update": (
        'dj-update="${1|replace,append,prepend,ignore|}"',
        "Controls how server patches merge children into this container.",
    ),
    "dj-ignore": ("dj-ignore", "Prevents djust VDOM patching from modifying this subtree."),
    "dj-ignore-attrs": (
        'dj-ignore-attrs="$1"',
        "Space-separated attribute names preserved across server patches.",
    ),
    "dj-hook": ('dj-hook="$1"', "Attaches a client-side JS lifecycle hook (`djust.hooks`)."),
    "dj-confirm": ('dj-confirm="$1"', "Prompts user confirmation before dispatching the event."),
    "dj-lock": ("dj-lock", "Disables the control while its event is in flight."),
    "dj-disable-with": (
        'dj-disable-with="$1"',
        "Replaces button text and disables it while its event is in flight.",
    ),
    "dj-loading.show": ("dj-loading.show", "Shows this element while an event is in flight."),
    "dj-loading.hide": ("dj-loading.hide", "Hides this element while an event is in flight."),
    "dj-loading.class": (
        'dj-loading.class="$1"',
        "Toggles CSS classes on this element while an event is in flight.",
    ),
    "dj-loading.disable": (
        "dj-loading.disable",
        "Disables this element while an event is in flight.",
    ),
    "dj-debounce": ('dj-debounce="${1:300}"', "Debounces event dispatch by milliseconds."),
    "dj-throttle": ('dj-throttle="${1:200}"', "Throttles event dispatch by milliseconds."),
    "dj-value-": (
        'dj-value-${1:name}="$2"',
        "Passes a typed parameter to the bound `@event_handler` (`dj-value-id:int`).",
    ),
    "dj-offline-queue": (
        "dj-offline-queue",
        "Queues `@offline_safe` mutations in IndexedDB when offline and replays on reconnect.",
    ),
    "dj-upload": ('dj-upload="$1"', "Binds a file input to a configured LiveView upload slot."),
    "dj-upload-drop": (
        'dj-upload-drop="$1"',
        "Turns this element into a drag-and-drop upload target.",
    ),
    "dj-virtual": ("dj-virtual", "Enables virtualized windowed rendering for large lists."),
    "dj-stream": ('dj-stream="$1"', "Targets a LiveView stream container for incremental appends."),
    "dj-prefetch": ("dj-prefetch", "Prefetches a link target on hover/focus intent."),
    "dj-lazy": ("dj-lazy", "Defers hydrating this embedded LiveView until visible."),
    "dj-flip": ("dj-flip", "Animates layout reordering with FLIP transitions."),
    "dj-transition": ('dj-transition="$1"', "Applies enter/leave CSS transitions on patch."),
    "dj-dialog": ("dj-dialog", "Binds a native `<dialog>` element to server open/close state."),
    "dj-sticky-scroll": (
        "dj-sticky-scroll",
        "Keeps a scrollable feed pinned to the bottom on new inserts.",
    ),
    "dj-auto-recover": (
        'dj-auto-recover="$1"',
        "Invokes a handler after reconnect to recover client form state.",
    ),
}

_ALL_DIRECTIVE_NAMES: Tuple[str, ...] = tuple(
    sorted(set(DIRECTIVES.keys()) | set(EXTRA_DIRECTIVES.keys()))
)

# Regex patterns for scanning HTML tags and attributes with exact character offsets.
_TAG_START_RE = re.compile(r"<([a-zA-Z][\w:-]*)(?=[\s/>])")
_ATTR_RE = re.compile(
    r"""([@:a-zA-Z_][\w:.-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""",
    re.S,
)
_CALL_SYNTAX_RE = re.compile(r"^\s*([a-zA-Z_][\w]*)\s*(?:\((.*)\))?\s*$", re.S)
_LEGACY_AT_EVENT_RE = re.compile(r"^@(click|input|change|submit|blur|focus|keydown|keyup)$")
_NOQA_RE = re.compile(r"\{#\s*noqa\b(?P<body>[^#]*)#\}")
_TYPECHECK_NOQA_RE = re.compile(r"djust_typecheck:\s*noqa")

_IF_KEYWORDS = frozenset(
    {"and", "or", "not", "in", "is", "True", "False", "None", "==", "!=", "<", ">", "<=", ">="}
)

# Scalar type compatibility helpers matching ADR-036 / 08-event-parsing.js.
_TYPE_ALIASES: Dict[str, str] = {
    "int": "int",
    "float": "float",
    "bool": "bool",
    "str": "str",
    "Decimal": "Decimal",
    "decimal.Decimal": "Decimal",
    "UUID": "UUID",
    "uuid.UUID": "UUID",
    "date": "date",
    "datetime.date": "date",
    "Any": "Any",
    "typing.Any": "Any",
}


@dataclass(frozen=True)
class ParsedAttr:
    name: str
    value: Optional[str]
    name_start: int
    name_end: int
    value_start: int
    value_end: int


@dataclass(frozen=True)
class ParsedTag:
    tag_name: str
    start: int
    end: int
    attrs: Tuple[ParsedAttr, ...]


class _OffsetIndex:
    """Fast O(log N) conversion between string offsets and 0-based (line, character)."""

    def __init__(self, text: str, base_line: int = 0, base_col: int = 0) -> None:
        self.base_line = base_line
        self.base_col = base_col
        self.starts: List[int] = [0]
        pos = 0
        for line in text.splitlines(keepends=True):
            pos += len(line)
            self.starts.append(pos)

    def position(self, offset: int) -> Position:
        import bisect

        idx = max(0, bisect.bisect_right(self.starts, offset) - 1)
        col = offset - self.starts[idx]
        if idx == 0:
            return Position(self.base_line, self.base_col + col)
        return Position(self.base_line + idx, col)

    def range(self, start: int, end: int) -> Range:
        return Range(self.position(start), self.position(end))


def _scan_tags(html_text: str) -> List[ParsedTag]:
    """Extract HTML start tags and their attributes in linear O(n) time."""
    tags: List[ParsedTag] = []
    n = len(html_text)
    pos = 0
    while pos < n:
        m = _TAG_START_RE.search(html_text, pos)
        if m is None:
            break
        tag_start = m.start()
        tag_name = m.group(1).lower()
        attrs_base = m.end()
        # Scan linearly to the matching '>' while respecting quoted attribute values.
        i = attrs_base
        quote: Optional[str] = None
        while i < n:
            ch = html_text[i]
            if quote is not None:
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == ">":
                break
            elif ch == "<":
                # Unclosed start tag before another '<': abandon this match.
                i = n
                break
            i += 1
        if i >= n or html_text[i] != ">":
            pos = attrs_base
            continue
        tag_end = i + 1
        attrs_end = i - 1 if i > attrs_base and html_text[i - 1] == "/" else i
        attrs_raw = html_text[attrs_base:attrs_end]
        parsed_attrs: List[ParsedAttr] = []
        for am in _ATTR_RE.finditer(attrs_raw):
            name = am.group(1)
            name_start = attrs_base + am.start(1)
            name_end = attrs_base + am.end(1)
            if am.group(2) is not None:
                val: Optional[str] = am.group(2)
                v_start = attrs_base + am.start(2)
                v_end = attrs_base + am.end(2)
            elif am.group(3) is not None:
                val = am.group(3)
                v_start = attrs_base + am.start(3)
                v_end = attrs_base + am.end(3)
            elif am.group(4) is not None:
                val = am.group(4)
                v_start = attrs_base + am.start(4)
                v_end = attrs_base + am.end(4)
            else:
                val = None
                v_start = name_end
                v_end = name_end
            parsed_attrs.append(
                ParsedAttr(
                    name=name,
                    value=val,
                    name_start=name_start,
                    name_end=name_end,
                    value_start=v_start,
                    value_end=v_end,
                )
            )
        tags.append(
            ParsedTag(
                tag_name=tag_name,
                start=tag_start,
                end=tag_end,
                attrs=tuple(parsed_attrs),
            )
        )
        pos = tag_end
    return tags


def _base_directive(attr_name: str) -> Optional[str]:
    """Return canonical directive name, stripping modifiers like ``dj-keydown.enter``."""
    if attr_name in DIRECTIVES:
        return attr_name
    base = attr_name.split(".", 1)[0]
    return base if base in DIRECTIVES else None


def _parse_event_entries(
    attr_name: str, raw_value: str, value_start: int
) -> List[Tuple[str, int, int, List[str]]]:
    """Parse ``dj-*`` event attribute into ``(handler_name, start_off, end_off, pos_args)``."""
    trimmed = raw_value.strip()
    if not trimmed or trimmed.startswith("[[") or "{{" in trimmed or "{%" in trimmed:
        return []

    base_name = _base_directive(attr_name) or attr_name
    directive = DIRECTIVES.get(base_name)
    grammar = directive.grammar if directive is not None else "call"

    if grammar == "shortcut":
        entries: List[Tuple[str, int, int, List[str]]] = []
        cursor = 0
        for part in raw_value.split(","):
            seg_start = value_start + cursor
            cursor += len(part) + 1
            tokens = part.strip().split(":")
            if len(tokens) >= 2:
                handler_name = tokens[1].strip()
                if handler_name:
                    rel_idx = part.find(handler_name)
                    h_start = seg_start + max(0, rel_idx)
                    entries.append((handler_name, h_start, h_start + len(handler_name), []))
        return entries

    if grammar == "raw":
        lead = len(raw_value) - len(raw_value.lstrip())
        h_start = value_start + lead
        return [(trimmed, h_start, h_start + len(trimmed), [])]

    m = _CALL_SYNTAX_RE.match(raw_value)
    if not m:
        return []
    handler_name = m.group(1)
    h_start = value_start + m.start(1)
    h_end = value_start + m.end(1)
    raw_args = m.group(2)
    pos_args: List[str] = []
    if raw_args is not None and raw_args.strip():
        pos_args = [a.strip() for a in _split_call_args(raw_args) if a.strip()]
    return [(handler_name, h_start, h_end, pos_args)]


def _split_call_args(raw: str) -> List[str]:
    """Split comma-separated call arguments respecting quoted strings and brackets."""
    parts: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    depth = 0
    escaped = False
    for ch in raw:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote is not None:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _normalize_type_hint(raw_hint: str) -> Tuple[str, bool]:
    """Normalize a Python annotation into ``(core_type, is_optional)``."""
    hint = raw_hint.strip()
    if not hint:
        return "Any", False
    is_opt = False
    # Optional[T]
    if hint.startswith("Optional[") and hint.endswith("]"):
        hint = hint[len("Optional[") : -1].strip()
        is_opt = True
    # T | None or None | T
    if "|" in hint:
        parts = [p.strip() for p in hint.split("|")]
        non_none = [p for p in parts if p != "None"]
        if len(non_none) < len(parts):
            is_opt = True
        if len(non_none) == 1:
            hint = non_none[0]
    if hint.startswith(("list[", "List[", "Sequence[")):
        return "list", is_opt
    if hint.startswith(("dict[", "Dict[", "Mapping[")):
        return "dict", is_opt
    return _TYPE_ALIASES.get(hint, hint), is_opt


def _literal_value_compatible(literal: str, type_hint: str) -> Optional[str]:
    """Return an error reason if a static literal cannot coerce to ``type_hint``."""
    core, is_opt = _normalize_type_hint(type_hint)
    if core == "Any" or not literal or "{{" in literal or "{%" in literal:
        return None
    stripped = literal.strip()
    if is_opt and stripped in ("", "None", "null"):
        return None
    if core == "int":
        try:
            int(stripped)
            return None
        except ValueError:
            return f"literal {stripped!r} is not a valid int"
    if core == "float":
        try:
            float(stripped)
            return None
        except ValueError:
            return f"literal {stripped!r} is not a valid float"
    if core == "bool":
        if stripped.lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
            return None
        return f"literal {stripped!r} is not a valid bool"
    return None


def _wire_hint_compatible(wire_hint: str, type_hint: str) -> Optional[str]:
    """Check ``dj-value-name:<wire_hint>`` against Python ``type_hint`` using ``STRICT_HINT_TYPES``."""
    core, _ = _normalize_type_hint(type_hint)
    if core == "Any":
        return None
    hint_lower = wire_hint.lower()
    if hint_lower == "str" or hint_lower == "string":
        if core not in ("str", "Decimal", "UUID", "date"):
            return f"wire hint ':{wire_hint}' yields str, incompatible with parameter type '{type_hint}'"
        return None
    if hint_lower not in STRICT_HINT_TYPES:
        return f"unknown dj-value wire type hint ':{wire_hint}'"
    allowed = STRICT_HINT_TYPES[hint_lower]
    if allowed is None:
        return None  # :json fits any type
    if "Any" in allowed:
        return None
    if core not in allowed:
        return (
            f"wire hint ':{wire_hint}' produces {'/'.join(allowed)}, "
            f"incompatible with parameter type '{type_hint}'"
        )
    return None


def _suppressed_codes(lines: List[str], zero_line: int) -> Set[str]:
    """Codes suppressed by ``{# noqa: T019 -- reason #}`` on this line or the line above."""
    codes: Set[str] = set()
    for ln in (zero_line, zero_line - 1):
        if 0 <= ln < len(lines):
            if _TYPECHECK_NOQA_RE.search(lines[ln]):
                codes.add("T030")
            for m in _NOQA_RE.finditer(lines[ln]):
                body = m.group("body").split("--", 1)[0]
                for tok in re.findall(r"[A-Za-z]\d+", body):
                    codes.add(tok.upper())
    return codes


def _extract_template_var_reads(html_text: str) -> Tuple[List[Tuple[str, int, int]], Set[str]]:
    """Extract top-level template variable references with exact character offsets and locals.

    Reuses ``djust_typecheck``'s blanking and regex rules so LSP diagnostics match
    ``manage.py djust_typecheck`` consistently.
    """
    cleaned = _blank_template_comments(_strip_verbatim_blocks(html_text))
    locals_bound: Set[str] = set()
    reads: List[Tuple[str, int, int]] = []

    # 1. {% for x in iterable %}, {% with a=expr %}, {% if expr %}, {% elif expr %}
    for tm in _TAG_RE.finditer(cleaned):
        tag_kw = tm.group(1)
        args = tm.group(2)
        args_base = tm.start(2)
        if tag_kw == "for":
            in_match = re.search(r"\bin\b", args)
            if in_match:
                lhs = args[: in_match.start()]
                rhs = args[in_match.end() :]
                rhs_base = args_base + in_match.end()
                for var in re.findall(r"[A-Za-z_][\w]*", lhs):
                    locals_bound.add(var)
                first_root = _DOTTED_ROOT_RE.search(rhs)
                if first_root and first_root.group(1) not in _IF_KEYWORDS:
                    reads.append(
                        (
                            first_root.group(1),
                            rhs_base + first_root.start(1),
                            rhs_base + first_root.end(1),
                        )
                    )
        elif tag_kw == "with":
            for assign in re.finditer(r"([A-Za-z_][\w]*)\s*=\s*([^\s]+)", args):
                locals_bound.add(assign.group(1))
                val_expr = assign.group(2)
                if not val_expr.startswith(("'", '"')) and not val_expr[0].isdigit():
                    root = _DOTTED_ROOT_RE.match(val_expr)
                    if root and root.group(1) not in _IF_KEYWORDS:
                        reads.append(
                            (
                                root.group(1),
                                args_base + assign.start(2) + root.start(1),
                                args_base + assign.start(2) + root.end(1),
                            )
                        )
        elif tag_kw in ("if", "elif"):
            blanked = _IF_LITERAL_RE.sub(lambda lit: " " * len(lit.group(0)), args)
            for rm in _DOTTED_ROOT_RE.finditer(blanked):
                name = rm.group(1)
                if name not in _IF_KEYWORDS:
                    reads.append((name, args_base + rm.start(1), args_base + rm.end(1)))
        elif tag_kw == "url":
            # {% url 'name' as var_name %}
            as_match = re.search(r"\bas\s+([A-Za-z_][\w]*)", args)
            if as_match:
                locals_bound.add(as_match.group(1))
        elif tag_kw == "blocktrans" or tag_kw == "blocktranslate":
            for assign in re.finditer(r"([A-Za-z_][\w]*)\s*=", args):
                locals_bound.add(assign.group(1))

    # 2. {{ variable }}
    for vm in _VAR_RE.finditer(cleaned):
        name = vm.group(1)
        reads.append((name, vm.start(1), vm.end(1)))

    return reads, locals_bound


def _analyze_template_region(
    html_text: str,
    views: List[ViewInfo],
    offsets: _OffsetIndex,
    raw_lines: List[str],
) -> List[Diagnostic]:
    """Run event-binding, parameter-type, and explicit-exposure variable diagnostics."""
    diagnostics: List[Diagnostic] = []
    tags = _scan_tags(html_text)

    # Combine handlers and exposed context across owning views (usually 1 view).
    all_handlers: Dict[str, HandlerInfo] = {}
    all_undecorated: Dict[str, HandlerInfo] = {}
    all_exposed: Set[str] = set(_ALWAYS_AVAILABLE)
    is_explicit = True
    owner_names: List[str] = []
    for view in views:
        owner_names.append(view.name)
        all_handlers.update(view.handlers)
        all_undecorated.update(view.undecorated_methods)
        all_exposed.update(view.all_exposed_context().keys())
        if view.exposure_policy == "legacy":
            is_explicit = False
    owner_label = ", ".join(owner_names) if owner_names else "LiveView"

    for tag in tags:
        # Collect dj-value-* attributes on this element once.
        value_attrs: Dict[str, Tuple[ParsedAttr, Optional[str]]] = {}
        for attr in tag.attrs:
            # T001: legacy @click / @input syntax
            legacy_m = _LEGACY_AT_EVENT_RE.match(attr.name)
            if legacy_m:
                pos = offsets.position(attr.name_start)
                if "T001" not in _suppressed_codes(raw_lines, pos.line - offsets.base_line):
                    replacement = f"dj-{legacy_m.group(1)}"
                    diagnostics.append(
                        Diagnostic(
                            range=offsets.range(attr.name_start, attr.name_end),
                            severity=DiagnosticSeverity.WARNING,
                            code="djust.T001",
                            message=(
                                f"Deprecated attribute '{attr.name}'; use '{replacement}' instead."
                            ),
                            data={"fix_kind": "replace", "replacement": replacement},
                        )
                    )
                continue

            if attr.name.startswith("dj-value-"):
                suffix = attr.name[len("dj-value-") :]
                wire_hint: Optional[str] = None
                param_name = suffix
                if ":" in suffix:
                    param_name, wire_hint = suffix.split(":", 1)
                param_name = param_name.replace("-", "_")

                pos = offsets.position(attr.name_start)
                if param_name in ROUTING_KEYS:
                    if "T022" not in _suppressed_codes(raw_lines, pos.line - offsets.base_line):
                        diagnostics.append(
                            Diagnostic(
                                range=offsets.range(attr.name_start, attr.name_end),
                                severity=DiagnosticSeverity.ERROR,
                                code="djust.T022",
                                message=(
                                    f"'{attr.name}' supplies reserved routing key '{param_name}'; "
                                    "djust injects routing context automatically."
                                ),
                            )
                        )
                else:
                    value_attrs[param_name] = (attr, wire_hint)

        if not views:
            continue

        # Check every dj-* event binding attribute on this tag.
        for attr in tag.attrs:
            base_dir = _base_directive(attr.name)
            if base_dir is None or attr.value is None:
                continue
            directive = DIRECTIVES[base_dir]
            entries = _parse_event_entries(base_dir, attr.value, attr.value_start)
            for handler_name, h_start, h_end, pos_args in entries:
                pos = offsets.position(h_start)
                suppressed = _suppressed_codes(raw_lines, pos.line - offsets.base_line)

                # T019: handler resolution
                if not EVENT_NAME.match(handler_name):
                    if "T019" not in suppressed:
                        diagnostics.append(
                            Diagnostic(
                                range=offsets.range(h_start, h_end),
                                severity=DiagnosticSeverity.ERROR,
                                code="djust.T019",
                                message=(
                                    f"Invalid event handler name '{handler_name}' on {attr.name}; "
                                    "names must be lowercase snake_case starting with a letter."
                                ),
                            )
                        )
                    continue

                handler = all_handlers.get(handler_name)
                if handler is None:
                    if "T019" not in suppressed:
                        if handler_name in all_undecorated:
                            msg = (
                                f"Method '{handler_name}' on {owner_label} is not decorated with "
                                "@event_handler and cannot be called from the browser."
                            )
                            data = None
                        else:
                            close = difflib.get_close_matches(
                                handler_name, sorted(all_handlers.keys()), n=1, cutoff=0.6
                            )
                            hint = f" Did you mean '{close[0]}'?" if close else ""
                            msg = (
                                f"Unknown event handler '{handler_name}' on {owner_label} "
                                f"for {attr.name}.{hint}"
                            )
                            data = (
                                {"fix_kind": "replace", "replacement": close[0]} if close else None
                            )
                        diagnostics.append(
                            Diagnostic(
                                range=offsets.range(h_start, h_end),
                                severity=DiagnosticSeverity.ERROR,
                                code="djust.T019",
                                message=msg,
                                data=data,
                            )
                        )
                    continue

                # T020 / T021: parameter contract & wire-type validation (ADR-036)
                param_map: Dict[str, ParamInfo] = {p.name: p for p in handler.params}
                supplied: Set[str] = set(directive.generated)
                if directive.payload == "form":
                    # Form submit supplies form field inputs dynamically; only validate explicit dj-value-*.
                    supplied.update(param_map.keys())

                # Positional inline args: dj-click="delete(item.id, 'bad')"
                for idx, raw_arg in enumerate(pos_args):
                    if idx >= len(handler.params):
                        if not handler.accepts_kwargs and "T020" not in suppressed:
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(attr.value_start, attr.value_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T020",
                                    message=(
                                        f"Too many positional arguments for '{handler_name}': "
                                        f"expected at most {len(handler.params)}, got {len(pos_args)}."
                                    ),
                                )
                            )
                        break
                    target_param = handler.params[idx]
                    supplied.add(target_param.name)
                    # Check literal inline arg (quoted string or number) against type hint.
                    if (raw_arg.startswith("'") and raw_arg.endswith("'")) or (
                        raw_arg.startswith('"') and raw_arg.endswith('"')
                    ):
                        unquoted = raw_arg[1:-1]
                        err = _literal_value_compatible(unquoted, target_param.type_hint)
                        if err and "T021" not in suppressed:
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(attr.value_start, attr.value_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T021",
                                    message=(
                                        f"Argument '{target_param.name}' of '{handler_name}' "
                                        f"expects {target_param.type_hint}: {err}."
                                    ),
                                )
                            )

                # Keyword dj-value-* attributes on the same element.
                for p_name, (v_attr, wire_hint) in value_attrs.items():
                    v_pos = offsets.position(v_attr.name_start)
                    v_suppressed = _suppressed_codes(raw_lines, v_pos.line - offsets.base_line)
                    if p_name in supplied and p_name in param_map and pos_args:
                        if "T020" not in v_suppressed:
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(v_attr.name_start, v_attr.name_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T020",
                                    message=(
                                        f"Parameter '{p_name}' for '{handler_name}' is supplied "
                                        "both positionally and via dj-value-*."
                                    ),
                                )
                            )
                    supplied.add(p_name)

                    if p_name not in param_map:
                        if not handler.accepts_kwargs and "T020" not in v_suppressed:
                            close_p = difflib.get_close_matches(
                                p_name, sorted(param_map.keys()), n=1, cutoff=0.6
                            )
                            hint_p = f" Did you mean 'dj-value-{close_p[0]}'?" if close_p else ""
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(v_attr.name_start, v_attr.name_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T020",
                                    message=(
                                        f"Unexpected parameter '{p_name}' for '{handler_name}' "
                                        f"(signature: {handler.signature_display()}).{hint_p}"
                                    ),
                                )
                            )
                        continue

                    p_info = param_map[p_name]
                    if wire_hint is not None:
                        w_err = _wire_hint_compatible(wire_hint, p_info.type_hint)
                        if w_err and "T021" not in v_suppressed:
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(v_attr.name_start, v_attr.name_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T021",
                                    message=(f"Parameter '{p_name}' of '{handler_name}': {w_err}."),
                                )
                            )
                    elif v_attr.value is not None:
                        lit_err = _literal_value_compatible(v_attr.value, p_info.type_hint)
                        if lit_err and "T021" not in v_suppressed:
                            diagnostics.append(
                                Diagnostic(
                                    range=offsets.range(v_attr.value_start, v_attr.value_end),
                                    severity=DiagnosticSeverity.ERROR,
                                    code="djust.T021",
                                    message=(
                                        f"Parameter '{p_name}' of '{handler_name}' "
                                        f"expects {p_info.type_hint}: {lit_err}."
                                    ),
                                )
                            )

                # Missing required parameters (for element/field/fixed payloads)
                if directive.payload != "form":
                    missing = [
                        p.name for p in handler.params if p.required and p.name not in supplied
                    ]
                    if missing and "T020" not in suppressed:
                        joined = ", ".join(missing)
                        diagnostics.append(
                            Diagnostic(
                                range=offsets.range(h_start, h_end),
                                severity=DiagnosticSeverity.ERROR,
                                code="djust.T020",
                                message=(
                                    f"Missing required parameter(s) for '{handler_name}': "
                                    f"{joined} (supply via dj-value-* or inline args)."
                                ),
                            )
                        )

    # Unsupplied template variables under explicit exposure (T030)
    if views:
        reads, locals_bound = _extract_template_var_reads(html_text)
        known_names = all_exposed | locals_bound
        severity = DiagnosticSeverity.ERROR if is_explicit else DiagnosticSeverity.WARNING
        for var_name, v_start, v_end in reads:
            if var_name in known_names or var_name.startswith("_"):
                continue
            pos = offsets.position(v_start)
            suppressed = _suppressed_codes(raw_lines, pos.line - offsets.base_line)
            if "T030" in suppressed:
                continue
            close_v = difflib.get_close_matches(var_name, sorted(known_names), n=1, cutoff=0.6)
            did_you_mean = f" Did you mean '{close_v[0]}'?" if close_v else ""
            # Check if assigned in mount() without state() on an explicit view!
            unexposed_mount = any(var_name in v.mount_attrs for v in views)
            if is_explicit and unexposed_mount:
                msg = (
                    f"Template variable '{var_name}' is assigned in {owner_label}.mount() "
                    f"but not explicitly exposed. Declare '{var_name} = state(...)' on "
                    f"{owner_label} or return it from get_context_data()."
                )
            else:
                msg = (
                    f"Template variable '{var_name}' is not supplied by {owner_label}."
                    f"{did_you_mean} Declare '{var_name} = state(...)' or expose it in "
                    "get_context_data()."
                )
            diagnostics.append(
                Diagnostic(
                    range=offsets.range(v_start, v_end),
                    severity=severity,
                    code="djust.T030",
                    message=msg,
                )
            )

    return diagnostics


def analyze_document(index: WorkspaceIndex, uri: str, text: str) -> List[Diagnostic]:
    """Compute LSP diagnostics for an open HTML template or Python LiveView file."""
    path = file_uri_to_path(uri)
    if path is None:
        return []

    if path.suffix in (".html", ".htm"):
        views = index.views_for_template(path, text)
        return _analyze_template_region(
            text,
            views,
            _OffsetIndex(text),
            text.splitlines(),
        )

    if path.suffix == ".py":
        diagnostics: List[Diagnostic] = []
        for view in index.views_in_file(path):
            if view.inline_template is not None:
                diagnostics.extend(
                    _analyze_template_region(
                        view.inline_template,
                        [view],
                        _OffsetIndex(
                            view.inline_template,
                            base_line=view.inline_template_line,
                            base_col=view.inline_template_col,
                        ),
                        view.inline_template.splitlines(),
                    )
                )
        return diagnostics

    return []


def _offset_at(text: str, line: int, character: int) -> int:
    lines = text.splitlines(keepends=True)
    if line < 0:
        return 0
    if line >= len(lines):
        return len(text)
    return sum(len(ln) for ln in lines[:line]) + min(character, len(lines[line]))


def _template_context_at(
    index: WorkspaceIndex,
    uri: str,
    text: str,
    line: int,
    character: int,
) -> Optional[Tuple[str, int, List[ViewInfo]]]:
    """Resolve ``(html_text, cursor_offset_in_html, owning_views)`` for HTML or inline Python template."""
    path = file_uri_to_path(uri)
    if path is None:
        return None
    if path.suffix in (".html", ".htm"):
        return text, _offset_at(text, line, character), index.views_for_template(path, text)
    if path.suffix == ".py":
        for view in index.views_in_file(path):
            if view.inline_template is None:
                continue
            tpl_lines = view.inline_template.splitlines()
            end_line = view.inline_template_line + max(0, len(tpl_lines) - 1)
            if view.inline_template_line <= line <= end_line:
                rel_line = line - view.inline_template_line
                rel_char = (
                    max(0, character - view.inline_template_col) if rel_line == 0 else character
                )
                return (
                    view.inline_template,
                    _offset_at(view.inline_template, rel_line, rel_char),
                    [view],
                )
    return None


def goto_definition(
    index: WorkspaceIndex,
    uri: str,
    text: str,
    line: int,
    character: int,
) -> List[Location]:
    """Resolve Go-to-Definition from ``dj-*`` handlers, ``dj-value-*``, ``{{ state }}``, and ``template_name``."""
    path = file_uri_to_path(uri)
    if path is None:
        return []

    # Python file: jump from template_name = "..." to the HTML template file!
    if path.suffix == ".py":
        for view in index.views_in_file(path):
            if view.template_name and view.template_name_line == line:
                resolved = index.resolve_template_path(view.template_name)
                if resolved is not None:
                    return [
                        Location(
                            uri=path_to_file_uri(resolved),
                            range=Range(Position(0, 0), Position(0, 0)),
                        )
                    ]

    ctx = _template_context_at(index, uri, text, line, character)
    if ctx is None:
        return []
    html_text, cursor, views = ctx
    if not views:
        return []

    handlers: Dict[str, HandlerInfo] = {}
    exposed: Dict[str, Any] = {}
    for view in views:
        handlers.update(view.handlers)
        exposed.update(view.all_exposed_context())

    # 1. Check HTML tags (dj-* event handlers & dj-value-* params)
    for tag in _scan_tags(html_text):
        if not (tag.start <= cursor <= tag.end):
            continue
        bound_handlers: List[HandlerInfo] = []
        for attr in tag.attrs:
            base_dir = _base_directive(attr.name)
            if base_dir is not None and attr.value is not None:
                for h_name, h_start, h_end, _ in _parse_event_entries(
                    base_dir, attr.value, attr.value_start
                ):
                    h_info = handlers.get(h_name)
                    if h_info is not None:
                        bound_handlers.append(h_info)
                        if h_start <= cursor <= h_end:
                            return [
                                Location(
                                    uri=path_to_file_uri(h_info.file_path),
                                    range=Range(
                                        Position(h_info.line, h_info.character),
                                        Position(h_info.line, h_info.character + len(h_info.name)),
                                    ),
                                )
                            ]

        for attr in tag.attrs:
            if attr.name.startswith("dj-value-") and attr.name_start <= cursor <= attr.name_end:
                param_name = attr.name[len("dj-value-") :].split(":", 1)[0].replace("-", "_")
                for h_info in bound_handlers:
                    for p in h_info.params:
                        if p.name == param_name:
                            return [
                                Location(
                                    uri=path_to_file_uri(h_info.file_path),
                                    range=Range(
                                        Position(p.line, p.character),
                                        Position(p.line, p.character + len(p.name)),
                                    ),
                                )
                            ]

    # 2. Check template variables {{ var }} / {% if var %}
    reads, _ = _extract_template_var_reads(html_text)
    for var_name, v_start, v_end in reads:
        if v_start <= cursor <= v_end:
            field_info = exposed.get(var_name)
            if field_info is not None and field_info.file_path is not None:
                return [
                    Location(
                        uri=path_to_file_uri(field_info.file_path),
                        range=Range(
                            Position(field_info.line, field_info.character),
                            Position(field_info.line, field_info.character + len(field_info.name)),
                        ),
                    )
                ]

    return []


def complete(
    index: WorkspaceIndex,
    uri: str,
    text: str,
    line: int,
    character: int,
) -> List[CompletionItem]:
    """Provide context-aware autocomplete for ``state()``, context keys, handlers, and ``dj-*``."""
    ctx = _template_context_at(index, uri, text, line, character)
    if ctx is None:
        return []
    html_text, cursor, views = ctx
    before = html_text[:cursor]

    handlers: Dict[str, HandlerInfo] = {}
    exposed: Dict[str, Any] = {}
    for view in views:
        handlers.update(view.handlers)
        exposed.update(view.all_exposed_context())

    # 1. Inside {{ ... }} or {% if/elif/for ... %} -> complete exposed state & context keys!
    last_var_open = before.rfind("{{")
    last_var_close = before.rfind("}}")
    last_tag_open = before.rfind("{%")
    last_tag_close = before.rfind("%}")
    in_mustache = last_var_open > last_var_close
    in_block_tag = last_tag_open > last_tag_close and bool(
        re.search(r"\{%\s*(?:if|elif|for\s+\w+\s+in|with\s+\w+=)\b", before[last_tag_open:])
    )
    if in_mustache or in_block_tag:
        items: List[CompletionItem] = []
        for name, info in sorted(exposed.items()):
            detail = f"{info.owner_class}.{name}"
            if info.kind == "state":
                detail = f"state({info.default_repr})" if info.default_repr else "state()"
                if info.type_hint:
                    detail = f"{info.type_hint} — {detail}"
            elif info.kind == "context":
                detail = f"get_context_data() key ({info.owner_class})"
            elif info.kind == "provider":
                detail = f"mixin provider key ({info.owner_class})"
            items.append(
                CompletionItem(
                    label=name,
                    kind=(
                        CompletionItemKind.FIELD
                        if info.kind == "state"
                        else CompletionItemKind.VARIABLE
                    ),
                    detail=detail,
                    sort_text=f"0_{name}",
                )
            )
        for builtin in sorted(_ALWAYS_AVAILABLE):
            if builtin not in exposed:
                items.append(
                    CompletionItem(
                        label=builtin,
                        kind=CompletionItemKind.VARIABLE,
                        detail="Django / djust template global",
                        sort_text=f"2_{builtin}",
                    )
                )
        return items

    # 2. Inside a dj-* event attribute value -> complete @event_handler methods!
    ev_attr_match = re.search(r"""(dj-[a-z-]+(?:\.[a-zA-Z0-9_.-]+)?)\s*=\s*["']([^"']*)$""", before)
    if ev_attr_match and _base_directive(ev_attr_match.group(1)) is not None:
        items = []
        for h_name, h_info in sorted(handlers.items()):
            decs = " ".join(f"@{d}" for d in h_info.decorators)
            doc_parts = [f"```python\n{h_info.signature_display()}\n```"]
            if decs:
                doc_parts.append(f"Decorators: `{decs}`")
            if h_info.docstring:
                doc_parts.append(h_info.docstring)
            items.append(
                CompletionItem(
                    label=h_name,
                    kind=CompletionItemKind.METHOD,
                    detail=h_info.signature_display(),
                    documentation="\n\n".join(doc_parts),
                    insert_text=h_name,
                    sort_text=f"0_{h_name}",
                )
            )
        return items

    # 3. Inside an open HTML start tag -> complete dj-value-* params and dj-* directives!
    last_lt = before.rfind("<")
    last_gt = before.rfind(">")
    if last_lt > last_gt:
        tag_fragment = before[last_lt:]
        # Typing dj-value-... -> suggest parameters of the handler bound on this tag!
        if re.search(r"\bdj-value-[a-zA-Z0-9_:-]*$", tag_fragment):
            items = []
            # Find handler referenced elsewhere in the same open tag.
            full_tag_end = html_text.find(">", last_lt)
            full_tag = html_text[last_lt : full_tag_end + 1] if full_tag_end != -1 else tag_fragment
            for m in re.finditer(
                r"""(dj-[a-z-]+(?:\.[a-zA-Z0-9_.-]+)?)\s*=\s*["']([^"']+)["']""", full_tag
            ):
                base_dir = _base_directive(m.group(1))
                if base_dir is not None:
                    for h_name, _, _, _ in _parse_event_entries(base_dir, m.group(2), 0):
                        bound_handler = handlers.get(h_name)
                        if bound_handler is None:
                            continue
                        for p in bound_handler.params:
                            core, _ = _normalize_type_hint(p.type_hint)
                            hint_suffix = f":{core}" if core in ("int", "float", "bool") else ""
                            label = f"dj-value-{p.name}{hint_suffix}"
                            items.append(
                                CompletionItem(
                                    label=label,
                                    kind=CompletionItemKind.PROPERTY,
                                    detail=f"{h_name}({p.name}: {p.type_hint})",
                                    insert_text=f'{label}="$1"',
                                    insert_text_format=InsertTextFormat.SNIPPET,
                                    sort_text=f"0_{p.name}",
                                )
                            )
            if items:
                return items

        # General dj-* attribute completion inside an HTML start tag
        if re.search(r"(?:\s|^)dj[a-zA-Z0-9_.:-]*$", tag_fragment) or tag_fragment.endswith(" "):
            items = []
            for d_name in _ALL_DIRECTIVE_NAMES:
                if d_name in DIRECTIVES:
                    d_spec = DIRECTIVES[d_name]
                    snippet = f'{d_name}="$1"'
                    doc = (
                        f"djust event directive (`grammar={d_spec.grammar}`, "
                        f"`payload={d_spec.payload}`)."
                    )
                    if d_spec.generated:
                        doc += f" Auto-supplies: `{', '.join(d_spec.generated)}`."
                else:
                    snippet, doc = EXTRA_DIRECTIVES[d_name]
                items.append(
                    CompletionItem(
                        label=d_name,
                        kind=CompletionItemKind.KEYWORD,
                        detail="djust directive",
                        documentation=doc,
                        insert_text=snippet,
                        insert_text_format=InsertTextFormat.SNIPPET,
                        sort_text=f"1_{d_name}",
                    )
                )
            return items

    return []


def hover(
    index: WorkspaceIndex,
    uri: str,
    text: str,
    line: int,
    character: int,
) -> Optional[Hover]:
    """Provide Markdown hover documentation for handlers, state variables, and directives."""
    ctx = _template_context_at(index, uri, text, line, character)
    if ctx is None:
        return None
    html_text, cursor, views = ctx
    offsets = _OffsetIndex(html_text)

    handlers: Dict[str, HandlerInfo] = {}
    exposed: Dict[str, Any] = {}
    for view in views:
        handlers.update(view.handlers)
        exposed.update(view.all_exposed_context())

    for tag in _scan_tags(html_text):
        if not (tag.start <= cursor <= tag.end):
            continue
        for attr in tag.attrs:
            if attr.name_start <= cursor <= attr.name_end:
                base_dir = _base_directive(attr.name)
                if base_dir is not None:
                    d = DIRECTIVES[base_dir]
                    body = f"**`{attr.name}`** — djust event directive (`{d.grammar}`, payload: `{d.payload}`)."
                    if d.generated:
                        body += f"\n\nAuto-supplied args: `{', '.join(d.generated)}`."
                    return Hover(contents=body, range=offsets.range(attr.name_start, attr.name_end))
                if attr.name in EXTRA_DIRECTIVES:
                    _, desc = EXTRA_DIRECTIVES[attr.name]
                    return Hover(
                        contents=f"**`{attr.name}`** — {desc}",
                        range=offsets.range(attr.name_start, attr.name_end),
                    )
            base_dir_val = _base_directive(attr.name)
            if base_dir_val is not None and attr.value is not None:
                for h_name, h_start, h_end, _ in _parse_event_entries(
                    base_dir_val, attr.value, attr.value_start
                ):
                    if h_start <= cursor <= h_end:
                        h_info = handlers.get(h_name)
                        if h_info is not None:
                            lines = [
                                f"```python\n{h_info.signature_display()}\n```",
                                f"Defined on `{h_info.owner_class}` (`{h_info.file_path.name}:{h_info.line + 1}`)",
                            ]
                            if h_info.docstring:
                                lines.append(h_info.docstring)
                            return Hover(
                                contents="\n\n".join(lines),
                                range=offsets.range(h_start, h_end),
                            )

    reads, _ = _extract_template_var_reads(html_text)
    for var_name, v_start, v_end in reads:
        if v_start <= cursor <= v_end and var_name in exposed:
            info = exposed[var_name]
            desc = f"**`{var_name}`** (`{info.kind}` on `{info.owner_class}`)"
            if info.type_hint:
                desc += f" — type `{info.type_hint}`"
            if info.default_repr:
                desc += f" — default `{info.default_repr}`"
            return Hover(contents=desc, range=offsets.range(v_start, v_end))

    return None


def code_actions(
    uri: str,
    diagnostics: List[Dict[str, Any]],
) -> List[CodeAction]:
    """Build quick-fix CodeActions from diagnostics carrying ``data.fix_kind == 'replace'``."""
    actions: List[CodeAction] = []
    for diag in diagnostics:
        data = diag.get("data")
        if not isinstance(data, dict) or data.get("fix_kind") != "replace":
            continue
        replacement = data.get("replacement")
        raw_range = diag.get("range")
        if not isinstance(replacement, str) or not isinstance(raw_range, dict):
            continue
        start = raw_range.get("start") or {}
        end = raw_range.get("end") or {}
        edit_range = Range(
            Position(int(start.get("line", 0)), int(start.get("character", 0))),
            Position(int(end.get("line", 0)), int(end.get("character", 0))),
        )
        code = str(diag.get("code") or "")
        actions.append(
            CodeAction(
                title=f"Replace with '{replacement}' ({code})"
                if code
                else f"Replace with '{replacement}'",
                kind="quickfix",
                edits={uri: [TextEdit(range=edit_range, new_text=replacement)]},
                is_preferred=True,
            )
        )
    return actions
