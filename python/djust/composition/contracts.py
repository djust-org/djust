"""Trusted declarations for a single host's composition vocabulary."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TypeVar


NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_NAME = NAME.pattern
_PATH = re.compile(rf"{_NAME}(?:\.{_NAME})*(?:\[\]\.{_NAME})?")
_SOURCE_NAME = re.compile(rf"{_NAME}(?:\.{_NAME})*")
_SCALARS = ("string", "number", "integer", "boolean")
T = TypeVar("T")


def _indexed(pairs: Iterable[tuple[str, T]]) -> Mapping[str, T]:
    result: dict[str, T] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate declaration: %s" % key)
        result[key] = value
    return MappingProxyType(result)


def _revision(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("revision must be a positive integer")


def _name(value: str) -> None:
    if not NAME.fullmatch(value):
        raise ValueError("expected an identifier")


def is_scalar(value: object, kind: str) -> bool:
    """Return whether a decoded JSON literal has the declared scalar type."""
    if kind == "string":
        return type(value) is str
    if kind == "integer":
        return type(value) is int
    if kind == "boolean":
        return type(value) is bool
    return kind == "number" and (
        type(value) is int or (type(value) is float and math.isfinite(value))
    )


@dataclass(frozen=True)
class Argument:
    """One named scalar argument, optionally restricted to a finite set of literals."""

    name: str
    kind: str
    required: bool = False
    choices: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        _name(self.name)
        object.__setattr__(self, "choices", tuple(self.choices))
        if self.kind not in _SCALARS or not all(is_scalar(v, self.kind) for v in self.choices):
            raise ValueError("unsupported argument kind or choice")


@dataclass(frozen=True)
class Field:
    """An exposed scalar path or a structural array of rows. Row fields use items[].key."""

    path: str
    kind: str
    uses: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "uses", tuple(self.uses))
        if self.kind not in (*_SCALARS, "rows", "uri"):
            raise ValueError("unsupported field kind")
        if not _PATH.fullmatch(self.path) or (self.kind == "rows" and "[]" in self.path):
            raise ValueError("unsupported field path")
        if self.kind == "rows" and self.uses:
            raise ValueError("rows expose only their declared fields")
        if any(use not in ("display", "navigate") for use in self.uses):
            raise ValueError("unsupported field use")


@dataclass(frozen=True)
class Source:
    """Local schema adapter input. Declare only paths and uses available to this host."""

    name: str
    revision: int
    fields: tuple[Field, ...]
    arguments: tuple[Argument, ...] = ()

    def __post_init__(self) -> None:
        if not _SOURCE_NAME.fullmatch(self.name):
            raise ValueError("expected a dotted source identifier")
        _revision(self.revision)
        object.__setattr__(self, "fields", tuple(self.fields))
        object.__setattr__(self, "arguments", tuple(self.arguments))
        fields = _indexed((field.path, field) for field in self.fields)
        _indexed((arg.name, arg) for arg in self.arguments)
        for path in fields:
            parent, row, _ = path.partition("[]")
            if row and (parent not in fields or fields[parent].kind != "rows"):
                raise ValueError("row field requires a declared rows path")
            parts = parent.split(".")
            if any(".".join(parts[:i]) in fields for i in range(1, len(parts))):
                raise ValueError("a declared field cannot also be an object")


@dataclass(frozen=True)
class Text:
    """Literal text with a character limit."""

    maximum: int = 120


@dataclass(frozen=True)
class SourceAlias:
    """A reference to a binding in the document."""


@dataclass(frozen=True)
class Binding:
    """A source path with an expected kind and purpose."""

    kind: str
    use: str


@dataclass(frozen=True)
class Rows:
    """A reference to an array of objects with a render-time row limit."""

    maximum: int = 100

    def __post_init__(self) -> None:
        if type(self.maximum) is not int or not 1 <= self.maximum <= 100:
            raise ValueError("row limit must be between 1 and 100")


@dataclass(frozen=True)
class Columns:
    """Columns are relative to the named sibling Rows property."""

    relative_to: str
    maximum: int = 8


CELL_BINDINGS: Mapping[str, Binding] = MappingProxyType(
    {"text": Binding("string", "display"), "link": Binding("uri", "navigate")}
)


@dataclass(frozen=True)
class ObjectProps:
    """A closed object with required, named properties."""

    fields: Mapping[str, Rule]

    def __post_init__(self) -> None:
        for name, rule in self.fields.items():
            _name(name)
            if isinstance(rule, Columns) and not isinstance(
                self.fields.get(rule.relative_to), Rows
            ):
                raise ValueError("Columns must reference a sibling Rows property")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))


@dataclass(frozen=True)
class ListOf:
    """A nonempty, bounded sequence of items with the same contract."""

    item: Rule
    maximum: int

    def __post_init__(self) -> None:
        if isinstance(self.item, Columns):
            raise ValueError("Columns must reference a sibling Rows property")


Rule = Text | SourceAlias | Binding | Rows | Columns | ObjectProps | ListOf


@dataclass(frozen=True)
class Block:
    """A registered node type and the child types it accepts."""

    name: str
    revision: int
    props: ObjectProps
    children: tuple[str, ...] = ()
    max_children: int = 0
    source_scope: str | None = None

    def __post_init__(self) -> None:
        _name(self.name)
        _revision(self.revision)
        object.__setattr__(self, "children", tuple(self.children))
        if self.source_scope is not None and not isinstance(
            self.props.fields.get(self.source_scope), SourceAlias
        ):
            raise ValueError("source_scope must name a SourceAlias property")


def _rule_manifest(rule: Rule) -> dict[str, Any]:
    if isinstance(rule, SourceAlias):
        return {"kind": "source_alias"}
    if isinstance(rule, Text):
        return {"kind": "text", "max_length": rule.maximum}
    if isinstance(rule, Binding):
        return {"kind": "binding", "type": rule.kind, "use": rule.use}
    if isinstance(rule, Rows):
        return {"kind": "rows", "max_rows": rule.maximum}
    if isinstance(rule, Columns):
        return {
            "kind": "columns",
            "relative_to": rule.relative_to,
            "min_items": 1,
            "max_items": rule.maximum,
            "default_kind": "text",
            "kinds": {k: _rule_manifest(v) for k, v in CELL_BINDINGS.items()},
        }
    if isinstance(rule, ListOf):
        return {
            "kind": "list",
            "min_items": 1,
            "max_items": rule.maximum,
            "item": _rule_manifest(rule.item),
        }
    return {"kind": "object", "fields": {k: _rule_manifest(v) for k, v in rule.fields.items()}}


@dataclass(frozen=True, init=False)
class Catalog:
    """Explicit, host-scoped allowlist. Each source version has its own contract."""

    blocks: Mapping[str, Block]
    sources: Mapping[tuple[str, int], Source]

    def __init__(self, *, blocks: Iterable[Block], sources: Iterable[Source]) -> None:
        object.__setattr__(self, "blocks", _indexed((block.name, block) for block in blocks))
        by_revision: dict[tuple[str, int], Source] = {}
        for source in sources:
            key = (source.name, source.revision)
            if key in by_revision:
                raise ValueError("duplicate source revision")
            by_revision[key] = source
        object.__setattr__(self, "sources", MappingProxyType(by_revision))

    def manifest(self) -> dict[str, Any]:
        """Return a detached JSON description of this catalog for authoring tools."""
        return {
            "version": 1,
            "blocks": [
                {
                    "name": b.name,
                    "revision": b.revision,
                    "source_scope": b.source_scope,
                    "children": [name for name in b.children if name in self.blocks],
                    "max_children": b.max_children,
                    "props": {k: _rule_manifest(v) for k, v in b.props.fields.items()},
                }
                for b in self.blocks.values()
            ],
            "sources": [
                {
                    "name": s.name,
                    "revision": s.revision,
                    "arguments": [
                        {
                            "name": a.name,
                            "kind": a.kind,
                            "required": a.required,
                            "choices": list(a.choices),
                        }
                        for a in s.arguments
                    ],
                    "fields": [
                        {"path": f.path, "kind": f.kind, "uses": list(f.uses)} for f in s.fields
                    ],
                }
                for s in self.sources.values()
            ],
        }
