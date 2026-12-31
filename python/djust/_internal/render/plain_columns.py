"""Rows a template reads only plain columns off, handed to the engine as plain data.

The render overlay (#3936) binds each model row to a floor proxy, so that a
template can walk a relation, call a method or print the row as Django would.
Most lists need none of that: ``{% for u in users %}{{ u.email }}{% endfor %}``
reads columns, and each read then crosses from Rust into Python. For such a list
the columns are read here, once, through the same floor, and the engine gets a
dict per row.

Both halves fail towards the proxies. :func:`plain_column_loops` accepts a name
only when every mention of it in the template is understood, and
:func:`column_rows` returns ``None`` when a value is not plain data.
"""

from __future__ import annotations

import inspect
import re
from datetime import datetime, time
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple
from uuid import UUID

# Django tags that hand the context to no other code. Any other tag that is not
# djust's own may read a list by a name it never writes in the template.
_DJANGO_TAGS = frozenset(
    "autoescape block blocktrans blocktranslate csrf_token cycle elif else empty extends "
    "filter firstof for get_current_language if load localize localtime now partial "
    "partialdef plural resetcycle spaceless static templatetag timezone trans translate "
    "url verbatim widthratio with".split()
)

_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_FILTER_NAME_RE = re.compile(r"\|\s*\w+")
_PATH_RE = re.compile(r"(?<![\w.])[A-Za-z_]\w*(?:\.\w+)*")
_LENGTH_RE = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\|length(?![\w:|])")
_FOR_RE = re.compile(r"for\s+(.+?)\s+in\s+(.+?)(?:\s+reversed)?\s*", re.DOTALL)

_CACHE_MAX = 256
_loops_cache: Dict[str, Dict[str, FrozenSet[str]]] = {}
_djust_tags: Optional[FrozenSet[str]] = None


def _djust_tag_names() -> FrozenSet[str]:
    """The tags djust's own libraries define and no other installed library redefines."""
    global _djust_tags
    if _djust_tags is None:
        from django.template.backends.django import get_installed_libraries
        from django.template.library import import_library

        own: Set[str] = set()
        other: Set[str] = set()
        for path in get_installed_libraries().values():
            names = import_library(path).tags
            (own if path.startswith("djust.") else other).update(names)
        _djust_tags = frozenset(own - other)
    return _djust_tags


def _paths(expression: str) -> List[str]:
    """Every dotted path in ``expression``, without its strings and filter names."""
    return _PATH_RE.findall(_FILTER_NAME_RE.sub(" ", _STRING_RE.sub(" ", expression)))


class _Reads:
    """What a template does with each name, gathered over its tokens."""

    def __init__(self) -> None:
        self.rows: Dict[str, Set[str]] = {}  # loop variable -> the names it iterates
        self.columns: Dict[str, Set[str]] = {}  # name -> the single segments read off it
        self.whole: Set[str] = set()  # names used in any other way

    def expression(self, text: str) -> None:
        for path in _paths(_LENGTH_RE.sub(" ", text)):
            name, _, rest = path.partition(".")
            if rest and "." not in rest:
                self.columns.setdefault(name, set()).add(rest)
            else:
                self.whole.add(name)

    def condition(self, text: str) -> None:
        """``{% if users %}`` and ``{% if users and not x %}`` ask only whether there are rows."""
        words = _STRING_RE.sub(" ", text).split()
        if all(word.isidentifier() for word in words) and not {"in", "is"} & set(words):
            return
        self.expression(text)

    def loop(self, text: str) -> bool:
        match = _FOR_RE.fullmatch(text)
        if match is None:
            return False
        targets, iterable = match.groups()
        if iterable.isidentifier() and targets.isidentifier():
            self.rows.setdefault(targets, set()).add(iterable)
        else:
            self.expression(iterable)
        return True


def _tokens(content: str) -> Iterator[Tuple[str, str]]:
    """``(tag name, its text)`` for each tag, ``("", text)`` for each ``{{ }}``."""
    from django.template.base import DebugLexer, TokenType

    in_comment = False
    for token in DebugLexer(content).tokenize():
        if token.token_type == TokenType.VAR:
            if not in_comment:
                yield "", token.contents
        elif token.token_type == TokenType.BLOCK:
            name = token.contents.split(None, 1)[0] if token.contents.split() else ""
            if name == "comment":
                in_comment = True
            elif name == "endcomment":
                in_comment = False
            elif not in_comment:
                yield name, token.contents


def _find_loops(content: str) -> Dict[str, FrozenSet[str]]:
    reads = _Reads()
    for tag, text in _tokens(content):
        arguments = text[len(tag) :]
        if tag.startswith("end"):
            continue
        if tag == "for":
            if not reads.loop(text):
                return {}
        elif tag in ("if", "elif"):
            reads.condition(arguments)
        elif not tag or tag in _DJANGO_TAGS:
            reads.expression(arguments)
        elif tag in _djust_tag_names():
            reads.expression(arguments)
            # A component may be given the name of a value instead of the value.
            for literal in _STRING_RE.findall(arguments):
                reads.whole.update(re.findall(r"[A-Za-z_]\w*", literal))
        else:
            return {}

    found: Dict[str, Set[str]] = {}
    refused = set(reads.whole)
    iterated = set().union(*reads.rows.values())
    for variable, names in reads.rows.items():
        for name in names:
            # A path off the list itself (``users.0``, ``users.count``) is no row column.
            if variable in reads.whole or variable in iterated or name in reads.columns:
                refused.add(name)
            found.setdefault(name, set()).update(reads.columns.get(variable, ()))
    return {name: frozenset(cols) for name, cols in found.items() if name not in refused}


def plain_column_loops(content: Optional[str]) -> Dict[str, FrozenSet[str]]:
    """The context names the template only loops over, with the columns it reads off the rows.

    ``{% if users %}`` and ``users|length`` are allowed beside the loop. Cached
    per template source; a template with a tag this module does not know has none.
    """
    if not content:
        return {}
    try:
        return _loops_cache[content]
    except KeyError:
        pass
    found = _find_loops(content)
    if len(_loops_cache) >= _CACHE_MAX:
        _loops_cache.clear()
    _loops_cache[content] = found
    return found


def _readable_columns(model: Any, row: Any, names: FrozenSet[str]) -> bool:
    """Are all of ``names`` ordinary columns of ``model`` that the floor lets through?"""
    from django.db.models.query_utils import DeferredAttribute

    from djust.serialization import DjangoJSONEncoder, _field_type_excluded_for

    if model.__getattribute__ is not object.__getattribute__:
        return False
    denied = DjangoJSONEncoder._get_denied_fields(row)
    allowed = DjangoJSONEncoder._get_allowlist_fields(row)
    optout = DjangoJSONEncoder._get_sensitive_optout_fields(row)
    columns = {field.attname for field in model._meta.concrete_fields}
    return all(
        name in columns
        and isinstance(inspect.getattr_static(model, name, None), DeferredAttribute)
        and DjangoJSONEncoder._attr_is_serializable(name, denied, allowed, optout)
        and not _field_type_excluded_for(model, name)
        for name in names
    )


def column_rows(value: Any, names: FrozenSet[str]) -> Optional[List[Dict[str, Any]]]:
    """``value``'s rows as dicts of ``names``, or ``None`` to keep the floor proxies.

    ``value`` is a QuerySet of models or a list of them. Each entry is what the
    row's proxy answers for that column.
    """
    from django.db.models import Model, QuerySet
    from django.db.models.query import ModelIterable

    from djust.serialization import _PLAIN_TYPES, _floored_result

    if isinstance(value, QuerySet):
        if value._iterable_class is not ModelIterable:
            return None
    elif type(value) is not list:
        return None
    rows = list(value)
    if not rows or not isinstance(rows[0], Model):
        return None
    model = type(rows[0])
    if not _readable_columns(model, rows[0], names):
        return None
    result = []
    for row in rows:
        if type(row) is not model:
            return None
        loaded = row.__dict__
        plain = {}
        for name in names:
            if name not in loaded:  # deferred: reading it is a query, as it always was
                return None
            item = loaded[name]
            kind = type(item)
            if kind not in _PLAIN_TYPES:
                if kind is not datetime and kind is not time and kind is not UUID:
                    return None
                item = _floored_result(item)
            plain[name] = item
        result.append(plain)
    return result
