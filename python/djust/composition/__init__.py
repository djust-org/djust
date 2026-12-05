"""Experimental, data-free compilation of host-declared workspace documents."""

from .blocks import BUILTIN_BLOCKS
from .compiler import CompiledDocument, CompositionError, compile_document
from .contracts import (
    Argument,
    Binding,
    Block,
    Catalog,
    Columns,
    Field,
    ListOf,
    ObjectProps,
    Rows,
    Source,
    SourceAlias,
    Text,
)

__all__ = [
    "BUILTIN_BLOCKS",
    "Argument",
    "Binding",
    "Block",
    "Catalog",
    "Columns",
    "CompiledDocument",
    "CompositionError",
    "Field",
    "ListOf",
    "ObjectProps",
    "Rows",
    "Source",
    "SourceAlias",
    "Text",
    "compile_document",
]
