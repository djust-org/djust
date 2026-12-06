"""Compile decoded JSON to immutable references, without resolving source data."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any

from .contracts import (
    CELL_BINDINGS,
    NAME,
    Binding,
    Catalog,
    Columns,
    Field,
    ListOf,
    ObjectProps,
    Rows,
    Rule,
    Source,
    SourceAlias,
    Text,
    is_scalar,
)

MAX_NODES = 60
MAX_DEPTH = 6
_NODE_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")


class CompositionError(ValueError):
    """Diagnostic with a stable code and path; messages exclude author/source values."""

    def __init__(self, code: str, path: str) -> None:
        self.code = code
        self.path = path
        super().__init__(f"{path or '$'}: {code}")


@dataclass(frozen=True)
class Selection:
    """A scalar field and the specific purpose for which it was selected."""

    path: str
    kind: str
    use: str


@dataclass(frozen=True)
class CompiledSource:
    """One pinned binding and the projection required by its consumers."""

    alias: str
    name: str
    revision: int
    args: Mapping[str, Any]
    selections: tuple[Selection, ...]


@dataclass(frozen=True)
class CompiledNode:
    """A checked node with normalized literal properties and stable identity."""

    id: str
    type: str
    revision: int
    props: Mapping[str, Any]
    children: tuple[CompiledNode, ...]


@dataclass(frozen=True)
class CompiledDocument:
    """An immutable plan. Field paths in each node are relative to its source scope."""

    version: int
    sources: tuple[CompiledSource, ...]
    root: CompiledNode


def _object(value: Any, path: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise CompositionError("object.expected", path)
    return value


def _child(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _closed(
    value: Any, path: str, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict:
    obj = _object(value, path)
    if any(key not in required and key not in optional for key in obj):
        raise CompositionError("property.unknown", path)
    for key in required:
        if key not in obj:
            raise CompositionError("property.required", _child(path, key))
    return obj


def _array(value: Any, path: str, minimum: int, maximum: int) -> list:
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise CompositionError("list.bounds", path)
    return value


def _text(value: Any, path: str, maximum: int) -> str:
    if type(value) is not str or not 1 <= len(value) <= maximum:
        raise CompositionError("text.expected", path)
    return value


def _args(source: Source, value: Any, path: str) -> Mapping[str, Any]:
    args = _object(value, path)
    declared = {arg.name: arg for arg in source.arguments}
    if any(key not in declared for key in args):
        raise CompositionError("argument.unknown", path)
    for key, arg in declared.items():
        if key not in args:
            if arg.required:
                raise CompositionError("argument.required", _child(path, key))
        elif not is_scalar(args[key], arg.kind) or (arg.choices and args[key] not in arg.choices):
            raise CompositionError("argument.value", _child(path, key))
    return MappingProxyType(dict(args))


class _Compiler:
    """Scratch state for one document; the catalog is never modified."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.sources: dict[str, Source] = {}
        self.args: dict[str, Mapping[str, Any]] = {}
        self.fields: dict[str, dict[str, Field]] = {}
        self.selections: dict[str, dict[Selection, None]] = {}
        self.ids: set[str] = set()

    def compile(self, document: Any) -> CompiledDocument:
        doc = _closed(document, "", ("version", "root"), ("data_bindings",))
        if type(doc["version"]) is not int or doc["version"] != 1:
            raise CompositionError("document.version", "version")
        bindings = _object(doc.get("data_bindings", {}), "data_bindings")
        if len(bindings) > MAX_NODES:
            raise CompositionError("source.limit", "data_bindings")
        for alias, value in bindings.items():
            if type(alias) is not str or not NAME.fullmatch(alias):
                raise CompositionError("source.alias", "data_bindings")
            path = f"data_bindings.{alias}"
            binding = _closed(value, path, ("source", "revision"), ("args",))
            name, revision = binding["source"], binding["revision"]
            if type(name) is not str or not any(n == name for n, _ in self.catalog.sources):
                raise CompositionError("source.unknown", path + ".source")
            if type(revision) is not int or (name, revision) not in self.catalog.sources:
                raise CompositionError("source.revision", path + ".revision")
            source = self.catalog.sources[name, revision]
            self.sources[alias] = source
            self.args[alias] = _args(source, binding.get("args", {}), path + ".args")
            self.fields[alias] = {f.path: f for f in source.fields}
            self.selections[alias] = {}
        root = self.node(doc["root"], "root", 1, None, None)
        sources = tuple(
            CompiledSource(
                alias, src.name, src.revision, self.args[alias], tuple(self.selections[alias])
            )
            for alias, src in sorted(self.sources.items())
        )
        return CompiledDocument(1, sources, root)

    def alias(self, value: Any, path: str) -> str:
        if type(value) is not str or value not in self.sources:
            raise CompositionError("source.alias", path)
        return value

    def node(
        self, value: Any, path: str, depth: int, scope: str | None, allowed: tuple[str, ...] | None
    ) -> CompiledNode:
        if depth > MAX_DEPTH or len(self.ids) >= MAX_NODES:
            raise CompositionError("node.limit", path)
        node = _closed(value, path, ("id", "type", "props"), ("children",))
        id_, kind = node["id"], node["type"]
        if type(id_) is not str or not _NODE_ID.fullmatch(id_):
            raise CompositionError("node.id", path + ".id")
        if id_ in self.ids:
            raise CompositionError("node.duplicate", path + ".id")
        self.ids.add(id_)
        if type(kind) is not str or kind not in self.catalog.blocks:
            raise CompositionError("block.unknown", path + ".type")
        if allowed is not None and kind not in allowed:
            raise CompositionError("block.child", path + ".type")
        block = self.catalog.blocks[kind]
        props_path = path + ".props"
        props = _object(node["props"], props_path)
        if block.source_scope is not None:
            scope = self.alias(
                props.get(block.source_scope), _child(props_path, block.source_scope)
            )
        normalized = self.object_props(block.props, props, props_path, scope)
        children = _array(node.get("children", []), path + ".children", 0, block.max_children)
        return CompiledNode(
            id_,
            kind,
            block.revision,
            normalized,
            tuple(
                self.node(child, f"{path}.children[{i}]", depth + 1, scope, block.children)
                for i, child in enumerate(children)
            ),
        )

    def field(self, name: Any, path: str, scope: str | None, binding: Binding | Rows) -> None:
        if scope is None:
            raise CompositionError("source.scope", path)
        field = self.fields[scope].get(name) if type(name) is str else None
        if field is None:
            raise CompositionError("field.unknown", path)
        if isinstance(binding, Rows):
            if field.kind != "rows":
                raise CompositionError("field.type", path)
            return
        if field.kind == "rows":
            raise CompositionError("field.type", path)
        if binding.use not in field.uses:
            raise CompositionError("field.use", path)
        if field.kind != binding.kind and not (
            field.kind == "integer" and binding.kind == "number"
        ):
            raise CompositionError("field.type", path)
        self.selections[scope][Selection(name, field.kind, binding.use)] = None

    def object_props(self, rule: ObjectProps, value: Any, path: str, scope: str | None) -> Mapping:
        obj = _closed(value, path, tuple(rule.fields))
        return MappingProxyType(
            {
                key: self.prop(prop, obj[key], _child(path, key), scope, obj)
                for key, prop in rule.fields.items()
            }
        )

    def prop(self, rule: Rule, value: Any, path: str, scope: str | None, siblings: dict) -> Any:
        if isinstance(rule, Text):
            return _text(value, path, rule.maximum)
        if isinstance(rule, SourceAlias):
            return self.alias(value, path)
        if isinstance(rule, ObjectProps):
            return self.object_props(rule, value, path, scope)
        if isinstance(rule, ListOf):
            items = _array(value, path, 1, rule.maximum)
            return tuple(
                self.prop(rule.item, item, f"{path}[{i}]", scope, {})
                for i, item in enumerate(items)
            )
        if isinstance(rule, Columns):
            rows = _closed(
                siblings[rule.relative_to],
                _child(path.rpartition(".")[0], rule.relative_to),
                ("path",),
            )
            items = _array(value, path, 1, rule.maximum)
            return tuple(
                self.column(item, f"{path}[{i}]", scope, rows["path"])
                for i, item in enumerate(items)
            )
        ref = _closed(value, path, ("path",))
        if isinstance(ref["path"], str) and "[]" in ref["path"]:
            # A root binding selects one value. Only a column supplies a row context.
            raise CompositionError("field.type", path + ".path")
        self.field(ref["path"], path + ".path", scope, rule)
        return MappingProxyType(dict(ref))

    def column(self, value: Any, path: str, scope: str | None, rows: Any) -> Mapping:
        column = _closed(value, path, ("label", "field"), ("kind",))
        label = _text(column["label"], path + ".label", 80)
        kind = column.get("kind", "text")
        if type(kind) is not str or kind not in CELL_BINDINGS:
            raise CompositionError("column.kind", path + ".kind")
        field = column["field"]
        if type(field) is not str or not NAME.fullmatch(field) or type(rows) is not str:
            raise CompositionError("field.unknown", path + ".field")
        self.field(f"{rows}[].{field}", path + ".field", scope, CELL_BINDINGS[kind])
        return MappingProxyType({"label": label, "field": field, "kind": kind})


def compile_document(document: object, *, catalog: Catalog) -> CompiledDocument:
    """Validate decoded JSON against an explicit host catalog, without invoking any provider."""
    return _Compiler(catalog).compile(document)
