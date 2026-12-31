"""
JITMixin - JIT auto-serialization for QuerySets and Models.
"""

import hashlib
import logging
import os
import re
import sys
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Tuple, cast

from djust._internal.render.render_caches import render_caches_enabled
from .._rust import (
    extract_item_key_only_reads,
    extract_own_reads,
    extract_printed_item_key_reads,
    extract_template_variables,
)
from ..optimization.codegen import (
    ALL_CHAIN_METHODS,
    all_methods_need_rows,
    all_row_cap,
    compile_serializer,
    generate_serializer_code,
)
from ..optimization.query_optimizer import (
    analyze_queryset_optimization,
    light_relation_parent_bound,
    optimize_queryset,
)
from ..serialization import CalledName, model_identity, normalize_django_value
from ..session_utils import _jit_serializer_cache, _get_model_hash

logger = logging.getLogger(__name__)

# Template source → its short sha256 (``_template_hash``). Keyed by the source
# itself, not ``id()``: an id is reused once its string is freed, and a cache
# keyed by it handed a new template the hash of an old one (and grew without
# bound, one entry per render). A dict lookup by the same string object costs
# an identity check, so a cached source (``_jit_template_content``) hashes once.
_template_hash_cache: Dict[str, str] = {}
_TEMPLATE_HASH_CACHE_MAX = 256


def expected_row_keys(paths: List[str]) -> int:
    """The top-level keys a row serialized by ``paths`` carries; a Rust row with fewer is rebuilt
    through the codegen. Computed from the paths each time: the path set depends on the model,
    the method reads and the resolved sort key (#3910, #4272), and a count cached per template
    and name once stood for another path set."""
    return len({path.split(".")[0] for path in paths})


# Pre-compiled regex for {% include %} — handles normal and doubled quotes from Rust resolver
_INCLUDE_RE = re.compile(
    r"\{%\s*include\s+(?:\"{1,2}([^\"]+)\"{1,2}|'{1,2}([^']+)'{1,2})(.*?)%\}",
    re.DOTALL,
)


# Cache template content hash → extract_template_variables() result.
# Keyed by SHA-256 content hash (not id()) so it survives GC and works across requests.
# Hot reload is safe: changed template content produces a different hash.
# Size cap: one entry per unique template file; typical djust apps have < 50 templates.
# If the cache exceeds 256 entries (defensive cap), it is cleared to prevent unbounded growth.
_variable_extraction_cache: Dict[str, Optional[dict]] = {}
_VARIABLE_EXTRACTION_CACHE_MAX = 256


def _cached_extract_template_variables(template_content: str) -> Optional[dict]:
    """Extract template variables with caching by content hash.

    Returns the variable paths map, or None if extraction failed.
    """
    content_hash = _template_hash(template_content)

    # One lookup, not `in` then `[]`: another thread may `.clear()` the cache
    # between the two (#3074). The cached value itself can be None.
    try:
        return _variable_extraction_cache[content_hash]
    except KeyError:
        pass

    try:
        result = extract_template_variables(template_content)
    except Exception:
        logger.debug("Rust template variable extractor unavailable, using fallback")
        result = None

    # Defensive size cap: clear cache if it grows beyond expected cardinality.
    if len(_variable_extraction_cache) >= _VARIABLE_EXTRACTION_CACHE_MAX:
        _variable_extraction_cache.clear()

    _variable_extraction_cache[content_hash] = result
    return result


def _paths_for_variable(variable_paths_map: Optional[dict], variable_name: str) -> List[str]:
    """The template paths read off the value named *variable_name* (#3788).

    A context name the template reads directly (``users``) is a key of the
    extraction map. A value reached THROUGH a container is not: with
    ``{"d": {"users": qs}}`` and ``{% for x in d.users %}{{ x.groups.all }}``,
    the map holds ``d: ["users", "users.groups.all", "users.username"]`` and no
    key ``d.users``, so a lookup by the dotted name found no path and the
    value was serialized as a flat field dict, with every relation the
    template walks missing. The dotted name is its root's paths with the
    leading segments removed.

    One resolver for the QuerySet, the model and the model-list producers
    (#1646): they each did their own ``map.get(name)``.
    """
    if not variable_paths_map:
        return []
    direct = variable_paths_map.get(variable_name)
    if direct:
        return list(direct)
    root, dot, rest = variable_name.partition(".")
    if not dot:
        return []
    prefix = rest + "."
    return [
        path[len(prefix) :] for path in variable_paths_map.get(root, ()) if path.startswith(prefix)
    ]


#: The prefix of a path naming a sort key held in a context VARIABLE: ``*key`` for
#: ``{% for u in users|dictsort:key %}`` (#3910). The extractor files it
#: (``djust_templates::parser::VARIABLE_KEY_PREFIX``) at a root, beside field
#: reads. It is never an attribute: :func:`split_variable_keys` takes it out and
#: :func:`resolve_variable_keys` turns it into the ONE column the sort reads.
VARIABLE_KEY_PREFIX = "*"


#: The path a ROOT read whole AND by field files (``{{ user }}{{ user.pk }}``,
#: ``djust_templates::parser::VALUE_TEXT_PATH``). For one model it is the model's
#: text, ``__str__``; for a list (``{{ rows|pprint }}``) the root paths describe
#: the items, and it is dropped (#3911). :func:`value_paths` decides.
VALUE_TEXT_PATH = "__djust_text__"

#: A row's text read beside its fields (``djust_templates::parser::ROW_TEXT_PATH``).
ROW_TEXT_PATH = "__str__"


def is_internal_path(path: str) -> bool:
    """A path the extractor files for the JIT, not a name the template reads (#3911/#3910)."""
    return (
        path.startswith(VARIABLE_KEY_PREFIX)
        or path == VALUE_TEXT_PATH
        or path == ROW_TEXT_PATH
        or path.endswith("." + ROW_TEXT_PATH)
    )


#: A relation's ``all`` read only for its length (``groups.all.__len__``,
#: ``djust_templates::parser::LENGTH_PATH``, #3862 item 3).
LENGTH_PATH = "__len__"


def _public_path(path: str) -> str:
    """``path`` as the template spells the read (#3862): a length read is a read of
    the ``all`` (``groups.all``), and an index the serializers keep to slice by
    (``groups.all.0.name``) names the same field as before (``groups.all.name``)."""
    if path.endswith("." + LENGTH_PATH):
        path = path[: -len(LENGTH_PATH) - 1]
    if any(part.isdigit() for part in path.split(".")):
        path = ".".join(part for part in path.split(".") if not part.isdigit())
    return path


#: The names a ``{% for a, b in ... %}`` tag binds (``-`` trim markers allowed).
_FOR_TARGETS = re.compile(r"\{%-?\s*for\s+(.+?)\s+in\s")


def _for_loop_variables(content: str) -> frozenset:
    """The names ``content``'s ``{% for %}`` tags bind as loop variables (#4318).

    The extraction lists a loop variable as a root beside its iterable (the
    JIT folds its reads onto the iterable); for the readers of
    :meth:`JITMixin.template_paths` it is not a context name.
    """
    names: set[str] = set()
    for targets in _FOR_TARGETS.findall(content):
        names.update(part.strip() for part in targets.split(",") if part.strip())
    return frozenset(names)


def public_template_paths(found: Optional[dict]) -> Dict[str, List[str]]:
    """The extraction map with the JIT's internal paths taken out, for every reader
    that wants the names and paths a template reads (``template_paths``,
    ``djust_audit``). Every name stays, the ``"*"`` wildcard included."""
    return {
        name: sorted({_public_path(path) for path in paths if not is_internal_path(path)})
        for name, paths in (found or {}).items()
    }


def split_variable_keys(paths: List[str]) -> "tuple[List[str], List[str]]":
    """``(paths without the JIT's root markers, the sort-key VARIABLES named)``.

    The ROOT text path (:data:`VALUE_TEXT_PATH`) is dropped: these are the paths
    of a list's ITEMS, and a list read whole is not each item read whole.
    """
    if not any(p == VALUE_TEXT_PATH or p.startswith(VARIABLE_KEY_PREFIX) for p in paths):
        return paths, []
    variables = [p[len(VARIABLE_KEY_PREFIX) :] for p in paths if p.startswith(VARIABLE_KEY_PREFIX)]
    kept = [p for p in paths if p != VALUE_TEXT_PATH and not p.startswith(VARIABLE_KEY_PREFIX)]
    return kept, variables


def value_paths(paths: List[str]) -> List[str]:
    """The paths of ONE model value: :data:`VALUE_TEXT_PATH` is its ``__str__``."""
    if VALUE_TEXT_PATH not in paths:
        return paths
    return sorted({ROW_TEXT_PATH if p == VALUE_TEXT_PATH else p for p in paths})


_MISSING = object()


def _lookup(context: Any, variable: str) -> Any:
    """``variable`` (``key``, ``sort.field``) read off *context* as a template reads a
    name: a mapping key, else an attribute. Nothing is called; a name starting with
    ``_`` is not read (Django refuses it)."""
    current = context
    for part in variable.split("."):
        if not part or part.startswith("_"):
            return _MISSING
        if isinstance(current, dict):
            current = current.get(part, _MISSING)
        else:
            current = getattr(current, part, _MISSING)
        if current is _MISSING:
            return _MISSING
    return current


def _column_names(model_class: Any) -> FrozenSet[str]:
    """A model's own non-relation columns, by name and attname, plus ``pk``."""
    meta = getattr(model_class, "_meta", None)
    if meta is None:
        return frozenset()
    names = {"pk"}
    for field in meta.concrete_fields:
        if not field.is_relation:
            names.add(field.name)
            names.add(field.attname)
    return frozenset(names)


def resolve_variable_keys(
    variables: List[str], context: Any, model_class: Any, view: Any = None
) -> List[str]:
    """The ONE column each ``dictsort:<variable>`` sorts by, read from the render's
    context (#3910).

    The row then carries that column beside the fields the template reads, and
    nothing else: the variable's value is a key only when it names one of the
    model's own non-relation columns (``_column_names``). A property, a
    ``get_*()`` method, a relation path, a private or numeric name, or a value
    that is not text resolves to no column, and the sort renders the empty loop
    a missing key gives (the fail-closed side). The serialization floor still
    decides whether the column ships: a floored or ``djust_exclude_fields``
    column is left out of the row and the loop is empty where Django sorts.

    *context* is the render's context dict; a LiveView with no context in hand
    (``serialize_for_template``) reads the name off the view instead.
    """
    if not variables:
        return []
    columns = _column_names(model_class)
    resolved = []
    for variable in variables:
        value = _MISSING
        if context is not None:
            value = _lookup(context, variable)
        if value is _MISSING and view is not None:
            value = _lookup(view, variable)
        if isinstance(value, str) and value in columns:
            resolved.append(value)
    return sorted(set(resolved))


_item_key_only_cache: Dict[str, dict] = {}


def _item_key_only_reads(template_content: str) -> dict:
    """``extract_item_key_only_reads`` by content hash, ``{}`` when it refuses."""
    content_hash = _template_hash(template_content)
    try:
        return _item_key_only_cache[content_hash]
    except KeyError:
        pass
    try:
        result = dict(extract_item_key_only_reads(template_content))
    except Exception:  # noqa: BLE001 — the paths extraction refuses the same template
        result = {}
    if len(_item_key_only_cache) >= _VARIABLE_EXTRACTION_CACHE_MAX:
        _item_key_only_cache.clear()
    _item_key_only_cache[content_hash] = result
    return result


_printed_item_key_cache: Dict[str, dict] = {}


def _printed_item_key_reads(template_content: str) -> dict:
    """``extract_printed_item_key_reads`` by content hash, ``{}`` when it refuses (#4267)."""
    content_hash = _template_hash(template_content)
    try:
        return _printed_item_key_cache[content_hash]
    except KeyError:
        pass
    try:
        result = dict(extract_printed_item_key_reads(template_content))
    except Exception:  # noqa: BLE001 — the paths extraction refuses the same template
        result = {}
    if len(_printed_item_key_cache) >= _VARIABLE_EXTRACTION_CACHE_MAX:
        _printed_item_key_cache.clear()
    _printed_item_key_cache[content_hash] = result
    return result


def _called_prefix(model_class: Any, key: str) -> Optional[str]:
    """The leading part of sort key *key* that names a method of the row, if any (#4267).

    ``get_username`` and ``get_username.upper`` both give ``get_username``; a relation's
    rows are followed (``user_set.all.get_full_name``), and the manager itself
    (``user_set`` before ``.all``) is a step, not a method key.
    """
    parts = key.split(".")
    for end in range(1, len(parts) + 1):
        if end < len(parts) and parts[end] == "all":
            continue
        prefix = ".".join(parts[:end])
        if _names_a_callable(model_class, prefix):
            return prefix
    return None


def called_sort_key_paths(
    model_class: Any,
    template_content: Optional[str],
    variable_name: str,
    key_variables: List[str] = (),  # type: ignore[assignment]
    context: Any = None,
    view: Any = None,
) -> FrozenSet[str]:
    """The row paths holding a called method that the template also sorts by (#4267).

    A ``dictsort`` key the template also reads (``extract_printed_item_key_reads``), a dotted
    key-only one, or the value of a ``dictsort:<variable>``, whose leading part names a method
    of the row model.
    Empty for every other template, which is what keeps their rows untouched.
    """
    if not template_content or model_class is None:
        return frozenset()
    keys = list(_paths_for_variable(_printed_item_key_reads(template_content), variable_name))
    # A key-only path THROUGH a printed method (``dictsort:'get_username.upper'`` beside
    # ``{{ u.get_username }}``): the row holds the method's part. A key-only method itself is
    # not in the row (``drop_callable_sort_keys``), so filing it is a no-op.
    keys.extend(
        key
        for key in _paths_for_variable(_item_key_only_reads(template_content), variable_name)
        if "." in key
    )
    for variable in key_variables:
        value = _lookup(context, variable) if context is not None else _MISSING
        if value is _MISSING and view is not None:
            value = _lookup(view, variable)
        if isinstance(value, str) and value:
            keys.append(value)
    if not keys:
        return frozenset()
    found = (_called_prefix(model_class, key) for key in keys)
    return frozenset(path for path in found if path)


def _file_called_key(node: Any, parts: List[str]) -> None:
    """Re-key ``parts[-1]`` of every row under ``parts`` as a :class:`CalledName`, in place
    and in its place (a row keeps its key order)."""
    if isinstance(node, list):
        for item in node:
            _file_called_key(item, parts)
        return
    if not isinstance(node, dict):
        return
    head = parts[0]
    if len(parts) > 1:
        _file_called_key(node.get(head), parts[1:])
        return
    if head not in node:
        return
    items = list(node.items())
    node.clear()
    node.update((CalledName(k) if k == head else k, v) for k, v in items)


def mark_called_sort_keys(
    rows: Any,
    model_class: Any,
    template_content: Optional[str],
    variable_name: str,
    key_variables: List[str] = (),  # type: ignore[assignment]
    context: Any = None,
    view: Any = None,
) -> Any:
    """*rows* with each :func:`called_sort_key_paths` key filed as a :class:`CalledName`.

    One rule for every row producer (the Rust ``serialize_queryset``, the generated code,
    the backend), applied to the rows they return, so they mark the same keys (#1646).
    """
    if not rows or not isinstance(rows, list):
        return rows
    paths = called_sort_key_paths(
        model_class, template_content, variable_name, key_variables, context, view
    )
    for path in paths:
        _file_called_key(rows, path.split("."))
    return rows


_queryset_method_roots_cache: Dict[str, FrozenSet[str]] = {}

#: The methods a template reads directly off a top-level QuerySet that the render
#: sidecar answers (:func:`queryset_method_roots`): the relation chain methods
#: plus ``all`` (#4270), whose rows (``{% for u in users.all %}``) and methods
#: (``{{ users.all.count }}``) the serialized row list cannot answer. Not
#: ``ALL_CHAIN_METHODS`` itself: that names what a RELATION's ``all`` is read
#: through, and its Rust twin depends on it.
QUERYSET_ROOT_METHODS = ALL_CHAIN_METHODS + ("all",)


def queryset_method_roots(template_content: Optional[str]) -> FrozenSet[str]:
    """Context names the template reads ``count`` / ``exists`` / ``first`` /
    ``last`` / ``all`` directly off (#4241, #4258, #4270;
    :data:`QUERYSET_ROOT_METHODS`).

    Read from ``extract_own_reads``, which does not file a ``{% for %}`` loop
    row's reads under the iterable: ``{% for o in qs %}{{ o.first }}`` reads
    ``first`` off a row, not off ``qs``, and must not make the QuerySet (and so
    ``{{ qs.query }}``) reachable through the render sidecar. A ``{% with %}``
    alias of the QuerySet still counts, since the alias is the value. A loop
    variable that shadows a context name still counts for that name (the
    extractor has no scoping). Cached per template hash; an empty or
    unparseable template reads nothing (fail closed: no capture).
    """
    if not template_content:
        return frozenset()
    content_hash = _template_hash(template_content)
    # One lookup, not `in` then `[]` (#3074).
    try:
        return _queryset_method_roots_cache[content_hash]
    except KeyError:
        pass
    try:
        own_reads = extract_own_reads(template_content)
    except Exception:  # noqa: BLE001 -- an unparseable template reads nothing
        logger.debug("extract_own_reads refused the template; no QuerySet capture")
        own_reads = {}
    methods = set(QUERYSET_ROOT_METHODS)
    result = frozenset(
        root
        for root, paths in own_reads.items()
        if any(path.split(".")[0] in methods for path in paths)
    )
    if len(_queryset_method_roots_cache) >= _VARIABLE_EXTRACTION_CACHE_MAX:
        _queryset_method_roots_cache.clear()
    _queryset_method_roots_cache[content_hash] = result
    return result


def _method_root_row_paths(model_class: Any, paths: List[str]) -> List[str]:
    """``paths`` without the ones a QuerySet METHOD answers (#4272), ``all.x`` read as ``x``.

    ``{{ qs.count }}`` / ``.exists`` / ``.first.x`` / ``.last.x`` read off a
    top-level QuerySet file ``count`` / ``first.x`` beside the row paths, but
    the render sidecar answers them (:func:`queryset_method_roots`), not the
    rows. Left in, they made each row one key short of what the Rust
    serializer ships, which sent every row through the codegen fallback (and
    a forward FK read whole through ``normalize_django_value``, which
    auto-calls the related model's ``get_*`` methods: one query per row). A
    model attribute of the same name is a row read and stays (the same rule
    as Rust ``all_is_read_through_methods``).
    """
    kept = []
    for path in paths:
        head, _, rest = path.partition(".")
        if head == "all" and not hasattr(model_class, head):
            # ``{% for u in users.all %}{{ u.x }}`` reads ``x`` off the same rows (#4270).
            if not rest:
                continue
            path = rest
            head, _, rest = path.partition(".")
            # ``all.1.username`` / ``all.__len__`` (#3862): an index or a length read
            # of the QuerySet's own ``all`` is answered from its rows too (#4326).
            if head.isdigit():
                if not rest:
                    continue
                path = rest
                head, _, rest = path.partition(".")
            if path == LENGTH_PATH:
                continue
        if head in ALL_CHAIN_METHODS and not hasattr(model_class, head):
            continue
        kept.append(path)
    return kept


_queryset_row_walk_cache: Dict[str, Dict[str, FrozenSet[str]]] = {}


def queryset_row_walk_paths(template_content: Optional[str]) -> Dict[str, FrozenSet[str]]:
    """The paths the template reads off each context name, row reads included
    (#4069).

    ``extract_template_variables`` files a ``{% for u in users %}`` loop row's
    reads under the iterable (``users: groups.all``) and drops numeric index
    segments (``users.0.groups.all`` -> ``groups.all``). An explicit view's
    native render uses it to decide which supplied QuerySet / model list must
    keep its evaluated rows for the render sidecar: a relation walk off a row
    (``u.groups.all``, ``u.groups.count``, ``{{ u.groups }}``) is answered only
    by a live row, never by the serialized column dict. Cached per template
    hash; an empty or unparseable template reads nothing (fail closed: no
    capture).

    The names a ``dictsort`` / ``dictsortreversed`` key reads (and no field
    beside it) are unioned in (#4264): ``{% for u in users|dictsort:'get_username' %}{{ u }}``
    files ``users: []`` in the extractor, the key being settled away, yet the key
    is a method Django never calls. Only the JIT drops it
    (``whole_rows_without_callable_sort_keys``), so the name has to reach
    ``rows_need_live_walk``.
    """
    if not template_content:
        return {}
    content_hash = _template_hash(template_content)
    try:
        return _queryset_row_walk_cache[content_hash]
    except KeyError:
        pass
    try:
        variables = extract_template_variables(template_content)
    except Exception:  # noqa: BLE001 -- an unparseable template reads nothing
        logger.debug("extract_template_variables refused the template; no row capture")
        variables = {}
    result = {root: frozenset(p for p in paths if p) for root, paths in variables.items() if paths}
    # A cached frozenset is never mutated: each union builds a new one (#4264).
    for root, keys in _item_key_only_reads(template_content).items():
        named = frozenset(k for k in keys if k)
        if named:
            result[root] = result.get(root, frozenset()) | named
    if len(_queryset_row_walk_cache) >= _VARIABLE_EXTRACTION_CACHE_MAX:
        _queryset_row_walk_cache.clear()
    _queryset_row_walk_cache[content_hash] = result
    return result


def rows_need_live_walk(model_class: Any, paths: FrozenSet[str], context: Any = None) -> bool:
    """Does any of *paths* walk past a row's serialized columns (#4069)?

    A path of two or more parts (``groups.all``, ``profile.name``) does; so
    does a single part that names a related manager or a method of the row
    model (``{{ u.groups }}``, ``{{ u.get_full_name }}``), read off the class
    without calling anything. A plain column (``username``) does not.

    A variable sort key (``dictsort:key``, filed as ``*key``) is named at
    render time (#4264). With *context* in hand it is resolved as the JIT
    resolves it (``_lookup``) and walks only when its value is a dotted path or
    names a callable of the row model: the JIT then drops a callable key
    (``whole_rows_without_callable_sort_keys``, #3919) where the normalized
    whole row would sort by the called value. A column or a property value
    stays on the normalized rows (Django sorts by it, and the JIT row carries a
    column only, #3910), as does a value that is missing or not text. With no
    *context* the name cannot be resolved and walks, to be safe.
    """
    for path in paths:
        if path.startswith(VARIABLE_KEY_PREFIX):
            if context is None:
                return True
            value = _lookup(context, path[len(VARIABLE_KEY_PREFIX) :])
            if isinstance(value, str) and value:
                if "." in value or (
                    model_class is not None and _names_a_callable(model_class, value)
                ):
                    return True
            continue
        if "." in path:
            return True
        if model_class is not None and _names_a_callable(model_class, path):
            return True
    return False


def _many_relation_model(model_class: Any, name: str) -> Any:
    """The model of the rows ``model_class().<name>.all`` yields, or ``None``."""
    for field in model_class._meta.get_fields():
        if not (field.many_to_many or field.one_to_many):
            continue
        accessor = (
            field.get_accessor_name()
            if field.auto_created and not field.concrete
            else getattr(field, "name", None)
        )
        if accessor == name:
            return field.related_model
    return None


def _names_a_callable(model_class: Any, path: str) -> bool:
    """Does ``path``'s LAST part name a method or a related manager of its row?

    Read off the CLASS (``inspect.getattr_static``), so nothing is called and no
    query runs: a plain function is a method, and a many-valued relation's
    descriptor hands out a manager. A field, a property or a forward relation is
    a value. The path is followed to the row its last part is read off: a
    forward relation to its model, a many-valued relation's ``.all`` to the
    model of its rows (``user_set.all.username`` asks about ``username`` of a
    ``User``).
    """
    import inspect

    from django.core.exceptions import FieldDoesNotExist
    from django.db.models.fields.related_descriptors import (
        ManyToManyDescriptor,
        ReverseManyToOneDescriptor,
    )

    parts = path.split(".")
    current = model_class
    at = 0
    while at < len(parts):
        name = parts[at]
        meta = getattr(current, "_meta", None)
        if meta is None:
            return False
        try:
            attr = inspect.getattr_static(current, name)
        except AttributeError:
            return False
        many = isinstance(attr, (ManyToManyDescriptor, ReverseManyToOneDescriptor))
        last = at == len(parts) - 1
        if last:
            return many or inspect.isfunction(attr) or isinstance(attr, (staticmethod, classmethod))
        if many:
            if parts[at + 1] != "all":
                return False
            current = _many_relation_model(current, name)
            at += 2
            continue
        try:
            field = meta.get_field(name)
        except FieldDoesNotExist:
            return False
        if not (field.is_relation and (field.many_to_one or field.one_to_one)):
            return False
        current = field.related_model
        at += 1
    return False


def callable_sort_keys(
    model_class: Any, template_content: Optional[str], variable_name: str
) -> FrozenSet[str]:
    """The sort keys of *variable_name*'s rows that name a method or a related manager
    and that nothing else in the template reads (#3919).

    ``{% for u in users|dictsort:'get_full_name' %}``: Django's ``dictsort``
    resolves the key without calling it, so it orders bound methods, raises, and
    renders an empty loop. A JIT row CALLS what it is given (a path row) or carries
    every ``get_*()`` result (a whole row), so the rows sorted by the method's
    text. Such a key is left out of the row instead and the sort fails as
    Django's does. A method the template also prints (``{{ u.get_full_name }}``)
    stays: the row needs it.
    """
    if not template_content or model_class is None:
        return frozenset()
    keys = _paths_for_variable(_item_key_only_reads(template_content), variable_name)
    return frozenset(key for key in keys if _names_a_callable(model_class, key))


def drop_callable_sort_keys(
    model_class: Any, template_content: Optional[str], variable_name: str, paths: List[str]
) -> List[str]:
    """``paths`` without a :func:`callable_sort_keys` key (#3919)."""
    if not paths:
        return paths
    drop = callable_sort_keys(model_class, template_content, variable_name)
    if not drop:
        return paths
    return [path for path in paths if path not in drop]


def whole_rows_without_callable_sort_keys(
    items: Any,
    template_content: Optional[str],
    variable_name: str,
    key_variables: List[str] = (),  # type: ignore[assignment]
    context: Any = None,
    view: Any = None,
) -> List[Any]:
    """``normalize_django_value`` per item, without a key that names a method or manager.

    The whole-row twin of :func:`drop_callable_sort_keys`: a row the template reads
    only whole carries every ``get_*()`` result, so ``dictsort:'get_username'`` (or
    ``dictsort:key`` with ``key = "get_full_name"``) over ``{{ u }}`` rows found the
    called value and sorted, where Django's empty loop is the answer (#3919).
    """
    rows = [normalize_django_value(item) for item in items]
    if not rows:
        return rows
    model_class = getattr(items, "model", None) or type(next(iter(items)))
    drop = set(callable_sort_keys(model_class, template_content, variable_name))
    for variable in key_variables:
        value = _lookup(context, variable) if context is not None else _MISSING
        if value is _MISSING and view is not None:
            value = _lookup(view, variable)
        if isinstance(value, str) and _names_a_callable(model_class, value):
            drop.add(value)
    if drop:
        for row in rows:
            if isinstance(row, dict):
                for key in drop:
                    row.pop(key, None)
    return rows


def _serializer_function_name(variable_name: str, template_hash: str) -> str:
    """``serialize_<name>_<hash>`` as a Python identifier (#3788).

    A nested value's name is dotted (``d.users``), and the generated source
    ``def serialize_d.users_...`` does not compile.
    """
    safe = re.sub(r"\W", "_", variable_name)
    return f"serialize_{safe}_{template_hash}"


def _template_hash(template_content: str) -> str:
    """The short sha256 of a template source, computed once per source."""
    try:
        return _template_hash_cache[template_content]
    except KeyError:
        pass
    digest = hashlib.sha256(template_content.encode()).hexdigest()[:8]
    if len(_template_hash_cache) >= _TEMPLATE_HASH_CACHE_MAX:
        _template_hash_cache.clear()
    _template_hash_cache[template_content] = digest
    return digest


# The JIT's extraction source per template (Point Guard N-37). Building it
# resolves the ``{% extends %}`` chain in Rust and reads every ``{% include %}``
# from disk, on every render that serializes a model. The result depends on
# the template's text and the template directories only, so it is kept per
# (source or name, directories) while templates are cached: with DEBUG off,
# when Django's cached loader serves a template unchanged until restart. With
# DEBUG on (hot reload edits templates) it is built on every render, as before.
_template_source_cache: Dict[Tuple[str, str, Tuple[str, ...]], str] = {}
_TEMPLATE_SOURCE_CACHE_MAX = 256


#: Whether a template's page shell could mount a child view, by template name, dirs
#: and the project's child-free libraries (``runtime._page_shell_may_register_children``,
#: #4295, #4298).
_shell_children_cache: Dict[Tuple[str, Tuple[str, ...], Tuple[str, ...]], bool] = {}
_SHELL_CHILDREN_CACHE_MAX = 256


#: The context names a root-less page shell reads (``template._shell_reads``,
#: #4417), by shell source, template name and dirs; None means "any name".
_shell_reads_cache: Dict[Tuple[str, Optional[str], Tuple[str, ...]], Optional[FrozenSet[str]]] = {}
_SHELL_READS_CACHE_MAX = 256


#: ``TemplateMixin.get_template()``'s result and the attributes it sets, by view
#: class, ``template_name``, dirs and template text (#4299):
#: ``(result, ((attr, value), ...))``.
_get_template_cache: Dict[
    Tuple[Any, str, Tuple[str, ...], str], Tuple[str, Tuple[Tuple[str, Any], ...]]
] = {}
_GET_TEMPLATE_CACHE_MAX = 256


def _remember_shell_children(
    key: Tuple[str, Tuple[str, ...], Tuple[str, ...]], answer: bool
) -> None:
    """Keep a page-shell scan answer, emptying the cache once it holds the cap."""
    if len(_shell_children_cache) >= _SHELL_CHILDREN_CACHE_MAX:
        _shell_children_cache.clear()
    _shell_children_cache[key] = answer


def _remember_shell_reads(
    key: Tuple[str, Optional[str], Tuple[str, ...]], reads: Optional[FrozenSet[str]]
) -> None:
    """Keep a page shell's context reads, emptying the cache once it holds the cap."""
    if len(_shell_reads_cache) >= _SHELL_READS_CACHE_MAX:
        _shell_reads_cache.clear()
    _shell_reads_cache[key] = reads


def _remember_get_template(
    key: Tuple[Any, str, Tuple[str, ...], str],
    entry: Tuple[str, Tuple[Tuple[str, Any], ...]],
) -> None:
    """Keep a ``get_template()`` result, emptying the cache once it holds the cap."""
    if len(_get_template_cache) >= _GET_TEMPLATE_CACHE_MAX:
        _get_template_cache.clear()
    _get_template_cache[key] = entry


def clear_template_source_caches() -> None:
    """Forget every cached extraction source, hash and variable map."""
    _template_source_cache.clear()
    _get_template_cache.clear()
    _shell_children_cache.clear()
    _shell_reads_cache.clear()
    _template_hash_cache.clear()
    _variable_extraction_cache.clear()
    _item_key_only_cache.clear()
    _printed_item_key_cache.clear()


def _template_source_key(view: Any) -> Optional[Tuple[str, str, Tuple[str, ...]]]:
    from ..utils import get_template_dirs

    full = getattr(view, "_full_template", None)
    named_source = getattr(view, "_named_partial_jit_source", None)
    template_name = getattr(view, "template_name", None)
    if named_source is None and template_name and "#" in template_name:
        import django

        if django.VERSION >= (6, 0) and template_name.partition("#")[2]:
            # The selected-body key is unavailable until the view resolves it.
            # Do not reuse an entry based only on the include stub.
            return None
    if named_source is not None:
        # The include stub stays constant while the selected base source can
        # change. Keep extraction caches keyed by the actual selected body.
        # Included templates are read independently of Django's cached base
        # loader and may change without changing this selected body. Resolve
        # those dependencies on each extraction rather than caching stale JIT
        # field sets. Named partials without includes remain cacheable.
        if _INCLUDE_RE.search(named_source):
            return None
        kind, ident = "named-partial", f"{getattr(view, 'template_name', '')}\n{named_source}"
    elif full and not _EXTENDS_STUB_RE.match(full):
        kind, ident = "full", full
    elif getattr(view, "template", None):
        kind, ident = "inline", view.template
    elif getattr(view, "template_name", None):
        kind, ident = "name", view.template_name
    else:
        return None
    if not isinstance(ident, str):
        return None
    return (kind, ident, tuple(get_template_dirs()))


def keep_rows_for_all_methods(view: Any, name: str, rows: Any) -> None:
    """Remember the evaluated rows of a top-level context value whose template
    reads a relation both as rows and through a QuerySet method (#3801).

    One serialized value cannot be both the list ``{% for g in u.groups.all %}``
    iterates and the object ``{{ u.groups.all.count }}`` reads, so the rows ship
    as a list and the method is answered from these raw rows: the render sidecar
    (``_sync_state_to_rust``) holds them under the context name, and the engine's
    guarded getattr walk -- the one ``DjustTemplateBackend`` renders through, with
    its ``alters_data`` / ``do_not_call_in_templates`` refusals and the
    serialization floor -- reads ``users.N.groups.all.count`` from them. It also
    holds an evaluated top-level QuerySet whose template reads one of its methods
    (``{{ qs.count }}``, #4241); its filled result cache answers it. Written
    to ``__dict__`` so it is not state; ``get_context_data`` resets it per render.

    An evaluated QuerySet is held as :func:`held_evaluated_queryset`, so
    ``{{ qs.all.count }}`` and ``{% for u in qs.all %}`` answer from the rows
    already fetched (#4270 review).
    """
    if _answers_all_from_its_rows(rows):
        rows = held_evaluated_queryset(rows)
    view.__dict__.setdefault("_all_method_rows", {})[name] = rows


def _keep_nested_evaluated(view: Any, original: Any, evaluated: Any, fetch: bool = True) -> None:
    """Remember the evaluated twin of a QuerySet inside a container (#4326), by the
    identity of the caller's QuerySet, for :func:`nested_raw_twin`. Dropped once the
    twins are built (:func:`drop_nested_evaluated`). ``fetch=False``: the template reads
    only ``count`` / ``exists`` off it (:func:`_reads_no_rows`), so the twin is the
    QuerySet itself and the sidecar runs the one ``COUNT`` / ``EXISTS`` Django would."""
    if not fetch:
        twin = evaluated
    else:
        if not _answers_all_from_its_rows(evaluated):
            list(evaluated)
        twin = held_evaluated_queryset(evaluated)
    view.__dict__.setdefault("_all_method_rows", {}).setdefault(_NESTED_EVALUATED, {})[
        id(original)
    ] = (original, twin)


#: QuerySet methods (on the QuerySet or on its ``all``) answered by one query that
#: reads no rows: ``{{ d.users.count }}`` is a ``COUNT``, not a fetch of every row.
_NO_ROW_METHODS = frozenset({"count", "exists", "all.count", "all.exists"})


def _reads_no_rows(model_class: Any, paths: List[str]) -> bool:
    """Is every one of ``paths`` a no-row method read (:data:`_NO_ROW_METHODS`), not a
    model attribute of the same name (#4326 review)?"""
    return bool(paths) and all(
        path in _NO_ROW_METHODS and not hasattr(model_class, path.split(".", 1)[0])
        for path in paths
    )


#: The ``_all_method_rows`` slot that holds :func:`_keep_nested_evaluated`'s twins. Not a
#: context name (a template name cannot start with ``_``), so the sidecar never ships it.
_NESTED_EVALUATED = "__djust_nested_evaluated__"
#: The ``_all_method_rows`` slot naming the containers :func:`nested_raw_twin` held, so
#: :func:`drop_nested_twins` can clear them on a render that skips the per-render reset.
_NESTED_TWINS = "__djust_nested_twins__"


def nested_raw_twin(view: Any, name: str, container: Any) -> None:
    """Hold a raw twin of the top-level ``container`` for the render sidecar (#4326).

    ``{"d": {"users": qs}}`` with ``{{ d.users.all|length }}``, or
    ``{{ x.groups.all.count }}`` beside ``{% for g in x.groups.all %}`` over
    ``d.users``: the container ships with the QuerySet serialized to a list, which
    answers neither ``all`` nor a relation method. The twin is a copy of the
    container's dicts and lists with each such QuerySet replaced by its EVALUATED
    clone (:func:`held_evaluated_queryset`), so the sidecar walk answers from the
    rows the JIT already fetched, with no second query. Only a container that holds
    one is kept; the eager value still wins every path it can answer.
    """
    kept = view.__dict__.get("_all_method_rows")
    if kept is None:
        return
    # ``name`` holds a container this render, so any rows under it are stale.
    kept.pop(name, None)
    held = kept.get(_NESTED_EVALUATED) or {}
    if not held:
        return
    found = [False]

    def twin(value: Any) -> Any:
        hit = held.get(id(value))
        if hit is not None and hit[0] is value:
            found[0] = True
            return hit[1]
        if type(value) is dict:
            return {k: twin(v) for k, v in value.items()}
        if type(value) is list:
            return [twin(v) for v in value]
        return value

    copied = twin(container)
    if found[0]:
        kept[name] = copied
        kept.setdefault(_NESTED_TWINS, set()).add(name)


def drop_nested_twins(view: Any) -> None:
    """Drop the container twins an earlier render held (#4326 review). A render on a
    ``preloaded_context`` skips the per-render reset of ``_all_method_rows``, so a twin
    for a name that no longer holds a method-read QuerySet would answer from stale rows.
    Called before this render's container walk, which holds this render's twins again."""
    kept = view.__dict__.get("_all_method_rows")
    if not kept:
        return
    for name in kept.pop(_NESTED_TWINS, ()):
        kept.pop(name, None)
    kept.pop(_NESTED_EVALUATED, None)


def drop_nested_evaluated(view: Any) -> None:
    """Forget :func:`_keep_nested_evaluated`'s QuerySets once every container's twin is
    built (#4326), so none outlives its render, even one on a ``preloaded_context``."""
    kept = view.__dict__.get("_all_method_rows")
    if kept:
        kept.pop(_NESTED_EVALUATED, None)


def _method_read_identity_rows(view: Any, queryset: Any, name: str) -> List[Any]:
    """The rows of a QuerySet the template reads only through its methods (``{{ qs.count }}``,
    ``{% for u in qs.all %}{{ u }}``, #4272/#4270 review): the sidecar answers every read, so
    each row ships as its identity map (its text, no column, no auto-called ``get_*``), with no
    serializer built per render. The evaluated QuerySet goes to the sidecar."""
    items = list(queryset)
    keep_rows_for_all_methods(view, name, queryset)
    return [model_identity(item) for item in items]


def _itself(value: Any) -> Any:
    return value


def _answers_all_from_its_rows(rows: Any) -> bool:
    """An evaluated QuerySet's ``all()`` is answered from its fetched rows (#4270 review). The
    gate the sidecar capture asks."""
    from django.db.models import QuerySet

    return isinstance(rows, QuerySet) and rows._result_cache is not None


def held_evaluated_queryset(queryset: Any) -> Any:
    """A clone of an EVALUATED ``queryset`` whose ``all()`` is itself (#4270 review).

    Django's ``all()`` is an unevaluated clone, so ``{% for u in users.all %}``
    re-ran the SELECT the JIT had just run, and lost its prefetched relations
    (``u.groups.all`` then queried per row). The clone shares the fetched rows
    (with their prefetch caches) and is never the caller's state QuerySet, which
    is not mutated. Every other method (``count``, ``exists``, a slice) already
    answers from a filled result cache as Django's does.
    """
    import functools

    held = queryset._chain()
    held._result_cache = queryset._result_cache
    held._prefetch_done = queryset._prefetch_done
    # An instance attribute: ``_chain()`` never copies it, so only this clone answers so.
    held.all = functools.partial(_itself, held)
    return held


def _jit_template_content(view: Any) -> Optional[str]:
    """``view._get_template_content()``, kept per template while templates are cached.

    A view (or an instance) that overrides ``_get_template_content`` is called
    every time: its answer may depend on more than the template.
    """
    if (
        "_get_template_content" in getattr(view, "__dict__", {})
        or getattr(type(view), "_get_template_content", None) is not JITMixin._get_template_content
        or not render_caches_enabled()
    ):
        return cast(Optional[str], view._get_template_content())
    key = _template_source_key(view)
    if key is None:
        return cast(Optional[str], view._get_template_content())
    try:
        return _template_source_cache[key]
    except KeyError:
        pass
    content = view._get_template_content()
    if content:
        if len(_template_source_cache) >= _TEMPLATE_SOURCE_CACHE_MAX:
            _template_source_cache.clear()
        _template_source_cache[key] = content
    return cast(Optional[str], content)


# A `_full_template` that is nothing but `{% extends "x" %}`: the child's
# real source lives behind the loader, so this carries zero variable paths.
_EXTENDS_STUB_RE = re.compile(r"^\s*\{%\s*extends\s+[^%]*%\}\s*$")


# (type, paths) -> compiled serializer, for serialize_for_template's non-model
# objects. Bounded like the other JIT caches.
_object_serializer_cache: Dict[Tuple[type, Tuple[str, ...]], Any] = {}
_OBJECT_SERIALIZER_CACHE_MAX = 256

_LEAF_TYPES = (str, bytes, int, float, bool, dict)


def _serialize_object_by_paths(value: Any, paths: List[str]) -> Any:
    """A non-model ``value`` reduced to ``paths`` (``serialize_for_template``)."""
    if value is None or isinstance(value, _LEAF_TYPES):
        return value
    if not paths:
        return normalize_django_value(value)
    key = (type(value), tuple(sorted(set(paths))))
    serializer = _object_serializer_cache.get(key)
    if serializer is None:
        name = type(value).__name__
        if not name.isidentifier():
            name = "Object"
        func_name = "serialize_object_%s" % hashlib.sha256(repr(key).encode()).hexdigest()[:8]
        try:
            code = generate_serializer_code(name, list(key[1]), func_name)
            serializer = compile_serializer(code, func_name)
        except (ValueError, SyntaxError):
            logger.debug("No path serializer for %s; using normalize_django_value", name)
            return normalize_django_value(value)
        if len(_object_serializer_cache) >= _OBJECT_SERIALIZER_CACHE_MAX:
            _object_serializer_cache.clear()
        _object_serializer_cache[key] = serializer
    return serializer(value)


def _recursive_queryset_relation(
    content: str, variable_name: str, *, single: bool = False
) -> Optional[str]:
    """Find the safe, direct self-recursive ORM pattern in extraction source.

    Other recursive patterns cannot be eagerly serialized correctly: their
    stopping conditions may depend on context that is only known at render
    time. Refuse them rather than silently truncating the model graph.
    """
    from django.template.base import DebugLexer, TokenType
    from .._rust import raw_block_end_tag

    marker = "djust:recursive-partial"
    if marker not in content:
        return None
    stack: list[tuple[str, list[str], bool]] = []
    relations = set()
    raw_end = None
    in_comment = False
    unknown_control = False
    for token in DebugLexer(content).tokenize():
        if token.token_type == TokenType.BLOCK:
            bits = token.split_contents()
            if raw_end:
                if bits and bits[0] == raw_end:
                    raw_end = None
                continue
            if bits and bits[0] == "comment":
                in_comment = True
                continue
            if bits and bits[0] == "endcomment":
                in_comment = False
                continue
            if in_comment:
                continue
            if bits:
                raw_end = raw_block_end_tag(bits[0])
                if raw_end:
                    continue
        elif raw_end or in_comment:
            continue
        if token.token_type == TokenType.COMMENT and token.contents.strip() == marker:
            loops = [i for i, frame in enumerate(stack) if frame[0] == "for"]
            if not loops:
                # Attribute the recursive alias to its context root before
                # rejecting other unsupported forms, so unrelated model and
                # QuerySet context values are not affected.
                condition_index = next(
                    (i for i in range(len(stack) - 1, -1, -1) if stack[i][0] == "if"),
                    None,
                )
                owner = ""
                if condition_index is not None and len(stack[condition_index][1]) > 1:
                    expression = stack[condition_index][1][1]
                    match = re.match(r"[A-Za-z][A-Za-z0-9_]*", expression)
                    owner = match.group() if match else ""
                    for tag, bits, _ in reversed(stack[:condition_index]):
                        if tag == "with":
                            for bit in bits[1:]:
                                if "=" in bit:
                                    alias, value = bit.split("=", 1)
                                    if alias == owner:
                                        match = re.match(r"[A-Za-z][A-Za-z0-9_]*", value)
                                        owner = match.group() if match else ""
                if owner and owner != variable_name:
                    continue
                if not single:
                    raise ValueError(
                        "Unsupported recursive partial over model collection without a direct loop"
                    )
                frames = stack
                if unknown_control or len(frames) not in (2, 3):
                    raise ValueError("Unsupported recursive partial over a single model")
                if len(frames) == 3:
                    prefix = frames[0]
                    if prefix[0] != "with" or len(prefix[1]) != 2 or prefix[2]:
                        raise ValueError("Unsupported recursive partial over a single model")
                    prefix_binding = prefix[1][1].split("=", 1)
                    if len(prefix_binding) != 2 or prefix_binding[1] != variable_name:
                        continue
                    alias = prefix_binding[0]
                    frames = frames[1:]
                else:
                    alias = variable_name
                single_condition, single_binding = frames
                if (
                    single_condition[0] != "if"
                    or single_binding[0] != "with"
                    or single_condition[2]
                    or single_binding[2]
                    or len(single_condition[1]) != 2
                    or len(single_binding[1]) != 2
                ):
                    raise ValueError("Unsupported recursive partial over a single model")
                match = re.fullmatch(
                    r"([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z][A-Za-z0-9_]*)",
                    single_condition[1][1],
                )
                if (
                    not match
                    or match.group(1) != alias
                    or single_binding[1][1] != f"{alias}={single_condition[1][1]}"
                ):
                    raise ValueError("Unsupported recursive partial over a single model")
                relations.add(match.group(2))
                continue
            if single:
                # A standalone model can recurse inside a loop over unrelated
                # data. That shape is not supported by the eager serializer.
                for tag, bits, _ in reversed(stack):
                    if tag == "if" and len(bits) > 1:
                        match = re.match(r"[A-Za-z][A-Za-z0-9_]*", bits[1])
                        if match and match.group() == variable_name:
                            raise ValueError("Unsupported recursive single model inside a loop")
                        break
                continue
            aliases = {
                bit.split("=", 1)[0]: bit.split("=", 1)[1]
                for name, bits, _ in stack
                if name == "with"
                for bit in bits[1:]
                if "=" in bit
            }

            def root_of(expression: str) -> str:
                visited = set()
                while True:
                    match = re.match(r"[A-Za-z][A-Za-z0-9_]*", expression)
                    if not match:
                        return ""
                    root = match.group()
                    if root not in aliases or root in visited:
                        return root
                    visited.add(root)
                    expression = aliases[root]

            associated = []
            for index in loops:
                bits = stack[index][1]
                try:
                    iterable = bits[bits.index("in") + 1]
                except (ValueError, IndexError):
                    raise ValueError("Unsupported recursive partial collection loop") from None
                if root_of(iterable) == variable_name:
                    associated.append(index)
            if not associated:
                continue
            loop = associated[-1]
            frames = stack[loop:]
            loop_bits = frames[0][1]
            valid = (
                not unknown_control
                and not any(frame[0] != "with" for frame in stack[:loop])
                and len(frames) == 3
                and all(not frame[2] for frame in frames)
                and [frame[0] for frame in frames] == ["for", "if", "with"]
                and len(loop_bits) == 4
                and loop_bits[2] == "in"
                and loop_bits[3] == variable_name
            )
            relation_match = None
            if valid:
                alias = loop_bits[1]
                condition = frames[1][1]
                binding = frames[2][1]
                relation_match = re.fullmatch(
                    r"([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z][A-Za-z0-9_]*)",
                    condition[1] if len(condition) == 2 else "",
                )
                valid = (
                    relation_match is not None
                    and relation_match.group(1) == alias
                    and len(binding) == 2
                    and binding[1] == f"{alias}={condition[1]}"
                )
            if not valid or relation_match is None:
                raise ValueError(
                    "Unsupported recursive partial over model collection; "
                    "use a direct if/with self-relation traversal"
                )
            relations.add(relation_match.group(2))
        elif token.token_type == TokenType.BLOCK:
            bits = token.split_contents()
            if not bits:
                continue
            name = bits[0]
            if name in {"for", "if", "with", "autoescape", "filter", "block", "comment"}:
                stack.append((name, bits, False))
            elif name.startswith("end"):
                closing = name[3:]
                if stack and stack[-1][0] == closing:
                    stack.pop()
            elif name in {"else", "elif", "empty"} and stack:
                old = stack[-1]
                stack[-1] = (old[0], old[1], True)
            elif name not in {"partial"}:
                unknown_control = True
                # Unknown tags may be custom control blocks. Conservatively
                # reject a loop that contains one rather than skipping a
                # data-dependent recursion guard such as ifchanged.
                for index, frame in enumerate(stack):
                    if frame[0] == "for":
                        stack[index] = (frame[0], frame[1], True)
    if len(relations) > 1:
        raise ValueError("Unsupported multiple recursive relations for one model collection")
    return next(iter(relations), None)


def _serialize_recursive_models(
    items: Any, rows: List[Any], relation: str, serializer: Any, initial_caches: Dict[int, bool]
) -> List[Any]:
    """Attach only template-requested fields along an authorized self-FK."""
    from django.core.exceptions import FieldDoesNotExist
    from django.db import models
    from ..optimization.codegen import emittable_names

    for item, row in zip(items, rows):
        current, output = item, row
        seen_objects: set[int] = set()
        seen_queries = set()
        while True:
            identity = id(current)
            if identity in seen_objects:
                raise RecursionError("Recursive partial encountered a cyclic model relation")
            if len(seen_objects) >= sys.getrecursionlimit():
                raise RecursionError("Recursive partial exceeded the Python recursion limit")
            seen_objects.add(identity)
            if relation not in emittable_names(current, [relation]):
                break
            try:
                field = current._meta.get_field(relation)
            except FieldDoesNotExist as exc:
                raise ValueError("Recursive partial requires a direct self-relation field") from exc
            if (
                not field.concrete
                or not (field.many_to_one or field.one_to_one)
                or field.related_model._meta.concrete_model is not current._meta.concrete_model
            ):
                raise ValueError("Recursive partial requires a direct self-relation field")
            if not initial_caches.get(id(current), False) and current.pk is not None:
                query_key = (current._meta.concrete_model, current._state.db, current.pk)
                if query_key in seen_queries:
                    raise RecursionError("Recursive partial encountered a cyclic model relation")
                seen_queries.add(query_key)
            child = getattr(current, relation)
            if child is None:
                output[relation] = None
                break
            if not isinstance(child, models.Model):
                raise ValueError("Recursive partial relation did not resolve to a model")
            if not bool(child):
                raise ValueError("Recursive partial cannot serialize a false-valued model relation")
            initial_caches[id(child)] = field.is_cached(child)
            child_row = serializer(child)
            output[relation] = child_row
            current, output = child, child_row
    return rows


class JITMixin:
    """JIT serialization: _jit_serialize_queryset, _jit_serialize_model, _get_template_content."""

    if TYPE_CHECKING:
        # Cooperating attributes supplied by the host class (LiveView,
        # live_view.py:291-292; _full_template is a render-time framework slot).
        # Declared type-only so the strict-island mypy run resolves them on the
        # mixin without a runtime change — this mixin is never instantiated
        # standalone.
        _full_template: Optional[str]
        template: Optional[str]
        template_name: Optional[str]

        def get_template(self) -> str: ...

    def _get_template_content(self) -> Optional[str]:
        """
        Get template source code for JIT variable extraction.

        Prefers the fully-resolved template (with inheritance) so that
        variables used in parent/base templates are also discovered.
        """
        # A Django named partial exposes only its selected body and called
        # helpers to JIT extraction, not unrelated sibling definitions.
        name = getattr(self, "template_name", None)
        if name and "#" in name:
            import django

            if django.VERSION >= (6, 0) and name.partition("#")[2]:
                selected = getattr(self, "_named_partial_jit_source", None)
                if selected is None:
                    self.get_template()
                    selected = getattr(self, "_named_partial_jit_source", None)
                if selected is not None:
                    return self._with_includes(selected)

        # Prefer the fully-resolved template (includes inherited blocks).
        # Since the inheritance fix, `_full_template` may be only an
        # `{% extends %}` stub (mixins/template.py keeps inheritance intact
        # for the initial GET); a stub has no variable paths, and returning
        # it here silently disabled JIT query optimization on every
        # inheritance-using view. Fall through to the resolver instead.
        # Both sources below are the template's own text, which can
        # ``{% include %}`` partials: inline them, as the ``template_name``
        # path does, or a variable read only inside a partial has no path and
        # the JIT serializes every field of its rows (Point Guard N-34).
        if hasattr(self, "_full_template") and self._full_template:
            if not _EXTENDS_STUB_RE.match(self._full_template):
                return self._with_includes(self._full_template)

        if hasattr(self, "template") and self.template:
            return self._with_includes(self.template)

        if hasattr(self, "template_name") and self.template_name:
            # Rust template inheritance resolution. An error RAISES (2.0); it
            # used to be swallowed, silently dropping JIT extraction to the
            # single-file source below.
            from djust._rust import resolve_template_inheritance

            # Use the shared get_template_dirs() helper so JIT extraction
            # resolves templates with the SAME search-dir collection (incl.
            # djust's own backend under APP_DIRS) as get_template() and
            # render_full_template — a hardcoded DjangoTemplates-only check
            # here dropped app-template dirs under the djust backend, the
            # same defect class as #1801 (#1646 parallel-path cure).
            from ..utils import get_template_dirs

            template_dirs = get_template_dirs()

            try:
                resolved = resolve_template_inheritance(self.template_name, template_dirs)
            except Exception as e:
                raise RuntimeError(
                    f"djust could not resolve template inheritance for "
                    f"{self.template_name!r} (searched {len(template_dirs)} template "
                    f"dirs: {template_dirs}): {e}"
                ) from e
            if resolved:
                # Also inline {% include %} directives so variable extraction
                # discovers variables used in included templates
                resolved = self._inline_includes(resolved, template_dirs)
                return resolved

            # Fallback to single-file template source
            try:
                from django.template.loader import get_template

                django_template = get_template(self.template_name)

                if hasattr(django_template, "template") and hasattr(
                    django_template.template, "source"
                ):
                    source: str = django_template.template.source
                    return source
                elif hasattr(django_template, "origin") and hasattr(django_template.origin, "name"):
                    with open(django_template.origin.name, "r") as f:
                        return f.read()
            except Exception as e:
                logger.debug("Could not load template for JIT: %s", e)
                return None

        return None

    def _with_includes(self, source: str) -> str:
        """``source`` with its static ``{% include %}`` partials inlined."""
        try:
            from ..utils import get_template_dirs

            return self._inline_includes(source, get_template_dirs())
        except Exception:  # noqa: BLE001 — extraction source only, never rendered
            # Value-free: the error can carry template text.
            logger.debug("Could not inline includes for JIT extraction")
            return source

    def template_paths(self) -> Dict[str, List[str]]:
        """The dotted paths the view's template reads, by top-level name.

        The same extraction the JIT serializes models by: the template with its
        ``{% extends %}`` chain and static ``{% include %}`` partials, loop
        variables folded onto their iterable (``{% for c in cards %}{{ c.title }}``
        gives ``cards: ["title"]``; ``c`` itself is not listed, since it is local to
        its block and nothing outside supplies it, #4318). A name read whole (``{{ card }}``) maps to
        an empty list. Returns ``{}`` when the template cannot be read or
        parsed.

        Use it with :meth:`serialize_for_template` to hand the template a value
        that is not a model.
        """
        # The cached source every internal caller reads (#4294): with render
        # caches on, a ``get_context_data()`` that calls this per key must not
        # re-resolve the inheritance and re-inline every include each time.
        content = _jit_template_content(self)
        if not content:
            return {}
        found = public_template_paths(_cached_extract_template_variables(content))
        loop_variables = _for_loop_variables(content)
        return {
            name: paths
            for name, paths in found.items()
            if name != "*" and name not in loop_variables
        }

    def serialize_for_template(self, value: Any, name: str) -> Any:
        """``value`` as the plain data the template reads under ``name``.

        A model, a QuerySet or a list of models goes through the JIT, exactly as
        a public attribute of that name would. Any other object (a dataclass of
        view logic, a presenter) is reduced to the paths the template reads of
        ``name`` (:meth:`template_paths`): attributes and properties by name, a
        ``get_*`` method called, a dict taken whole, and a list or tuple item by
        item. The serialization floor (``DJUST_SENSITIVE_FIELDS``,
        ``djust_exclude_fields``) applies as it does to a model.

        So a ``get_context_data()`` override can hand the renderer plain data
        instead of the live object (which is not JSON, and which djust warns
        about on every render)::

            def get_context_data(self, **kwargs):
                context = super().get_context_data(**kwargs)
                context["cards"] = self.serialize_for_template(self._cards, "cards")
                return context

        With no path for ``name`` (the template prints the object whole, or
        does not use it), the value goes through ``normalize_django_value``.
        """
        from django.db import models
        from django.db.models import QuerySet

        from ..utils import is_model_list

        content = _jit_template_content(self) or ""  # cached, as template_paths (#4294)
        if isinstance(value, QuerySet):
            return self._jit_serialize_queryset(value, content, name)
        if isinstance(value, models.Model):
            return self._jit_serialize_model(value, content, name)
        if is_model_list(value):
            return self._jit_serialize_model_list(value, content, name)
        # The raw extraction, not ``template_paths()``: an object read whole AND
        # by field carries its text, as a model does (#3911). A list's items take
        # ``__str__``; one object takes its root text path as ``__str__``.
        raw = _paths_for_variable(
            _cached_extract_template_variables(content) if content else None, name
        )
        if isinstance(value, (list, tuple)):
            paths, _ = split_variable_keys(raw)
            return [_serialize_object_by_paths(item, paths) for item in value]
        paths, _ = split_variable_keys(value_paths(raw))
        return _serialize_object_by_paths(value, paths)

    @staticmethod
    def _inline_includes(template_content: str, template_dirs: List[str]) -> str:
        """Inline {% include "..." %} directives for variable extraction.

        Static include arguments become scoped ``with`` bindings for extraction.
        ``only`` masks unbound roots in the partial. This is extraction source,
        never the template passed to the renderer. Variable includes remain
        unresolved; nested static includes are bounded to five levels.
        """

        def resolve(content: str, depth: int = 0) -> str:
            if depth > 5:
                return content

            def replacer(match: "re.Match[str]") -> str:
                from django.utils.text import smart_split

                include_path = match.group(1) or match.group(2)
                import django

                base_path, separator, partial_name = include_path.partition("#")
                named_partial = django.VERSION >= (6, 0) and separator and partial_name
                bits = list(smart_split(match.group(3).strip()))
                only = "only" in bits
                if only:
                    bits.remove("only")
                assignments = {}
                if bits:
                    if bits.pop(0) != "with":
                        return match.group(0)
                    for bit in bits:
                        name, sep, value = bit.partition("=")
                        if not sep or not name.isidentifier() or not value:
                            return match.group(0)
                        assignments[name] = value
                for tpl_dir in template_dirs:
                    full_path = os.path.join(tpl_dir, base_path if named_partial else include_path)
                    if os.path.isfile(full_path):
                        try:
                            with open(full_path, "r") as f:
                                included = f.read()
                            if named_partial:
                                from djust._internal.render.named_partials import (
                                    selected_partial_source,
                                )

                                included = selected_partial_source(
                                    included, base_path, partial_name
                                )
                            included = resolve(included, depth + 1)
                            if only:
                                roots = _cached_extract_template_variables(included)
                                if roots is None:
                                    return match.group(0)
                                for root in roots:
                                    if root.isidentifier() and root not in assignments:
                                        assignments[root] = '""'
                            if assignments:
                                bindings = " ".join(f"{k}={v}" for k, v in assignments.items())
                                return "{% with " + bindings + " %}" + included + "{% endwith %}"
                            return included
                        except Exception as e:
                            logger.debug("Failed to read included template %s: %s", full_path, e)
                return match.group(0)  # Keep original if not found

            # Match only executable template tokens. A raw block, verbatim
            # section, or comment may contain include-looking literal text.
            from django.template.base import DebugLexer, TokenType
            from .._rust import raw_block_end_tag
            from ..components.rust_handlers import RAW_BODY_SEGMENT_TAGS, RAW_BODY_TAGS

            replacements = []
            in_comment = False
            raw_end = None
            # Open raw-body tags that have separator tokens (``split_pane``/``pane``).
            segment_stack: list = []
            for token in DebugLexer(content).tokenize():
                if token.token_type != TokenType.BLOCK:
                    continue
                bits = token.split_contents()
                if not bits:
                    continue
                if raw_end is not None:
                    if bits[0] == raw_end:
                        raw_end = None
                    continue
                if bits[0] == "comment":
                    in_comment = True
                elif bits[0] == "endcomment":
                    in_comment = False
                elif not in_comment:
                    # Component bodies (``tabs``, ``split_pane``) are template source rendered
                    # with the same context: descend into them. Every other raw tag keeps its skip.
                    raw_end = None if bits[0] in RAW_BODY_TAGS else raw_block_end_tag(bits[0])
                    if bits[0] in RAW_BODY_SEGMENT_TAGS:
                        segment_stack.append(bits[0])
                    elif segment_stack and bits[0] == "end" + segment_stack[-1]:
                        segment_stack.pop()
                    elif segment_stack and bits[0] == RAW_BODY_SEGMENT_TAGS[segment_stack[-1]]:
                        # Not a tag outside its parent, so the extractor cannot parse it.
                        replacements.append((token.position, ""))
                    if bits[0] == "include":
                        start, end = token.position
                        match = _INCLUDE_RE.fullmatch(content[start:end])
                        if match:
                            replacements.append(((start, end), replacer(match)))
            for (start, end), replacement in reversed(replacements):
                content = content[:start] + replacement + content[end:]
            return content

        from ..template_libraries import library_render_scope

        with library_render_scope():
            return resolve(template_content)

    def _jit_serialize_queryset(
        self,
        queryset: Any,
        template_content: str,
        variable_name: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> List[Any]:
        """
        Apply JIT auto-serialization to a Django QuerySet.

        Automatically:
        1. Extracts variable access patterns from template
        2. Generates optimized select_related/prefetch_related calls
        3. Compiles custom serializer function
        4. Caches serializer for reuse
        """
        try:
            recursive_relation = _recursive_queryset_relation(template_content, variable_name)
            variable_paths_map = _cached_extract_template_variables(template_content)
            if variable_paths_map is None:
                if recursive_relation:
                    raise ValueError("Cannot extract recursive partial model fields")
                return [normalize_django_value(obj) for obj in queryset]
            paths_for_var, key_variables = split_variable_keys(
                _paths_for_variable(variable_paths_map, variable_name)
            )
            original_queryset = queryset
            # A QuerySet inside a container (``d.users``) whose own ``all`` /
            # ``count`` / ... the template reads, or a relation of its rows read as
            # rows AND through a method (#4326): the serialized list answers neither,
            # so the evaluated QuerySet is kept for the container's raw twin
            # (:func:`nested_raw_twin`), which the render sidecar walks.
            nested_method_read = False
            if "." in variable_name:
                row_paths = _method_root_row_paths(queryset.model, paths_for_var)
                nested_method_read = row_paths != paths_for_var or all_methods_need_rows(
                    queryset.model, row_paths
                )
                if paths_for_var and not row_paths and not key_variables and not recursive_relation:
                    root, _, rest = variable_name.partition(".")
                    if _reads_no_rows(queryset.model, paths_for_var) and rest not in (
                        (variable_paths_map or {}).get(root) or ()
                    ):
                        # Only ``count`` / ``exists``: no row is fetched (#4326 review).
                        _keep_nested_evaluated(self, original_queryset, queryset, fetch=False)
                        return []
                    items = list(queryset)
                    _keep_nested_evaluated(self, original_queryset, queryset)
                    return [model_identity(item) for item in items]
                paths_for_var = row_paths
            elif variable_name in queryset_method_roots(template_content):
                row_paths = _method_root_row_paths(queryset.model, paths_for_var)
                if paths_for_var and not row_paths and not key_variables and not recursive_relation:
                    return _method_read_identity_rows(self, queryset, variable_name)
                paths_for_var = row_paths
            # Only beside field reads: rows read whole carry every column already.
            sort_keys = (
                resolve_variable_keys(key_variables, context, queryset.model, self)
                if paths_for_var
                else []
            )
            paths_for_var = sorted(set(paths_for_var) | set(sort_keys))
            paths_for_var = drop_callable_sort_keys(
                queryset.model, template_content, variable_name, paths_for_var
            )

            if not paths_for_var and recursive_relation:
                raise ValueError("Cannot extract recursive partial model fields")
            if not paths_for_var:
                logger.debug(
                    "[JIT] No paths found for '%s', using DjangoJSONEncoder fallback",
                    variable_name,
                )
                return whole_rows_without_callable_sort_keys(
                    queryset, template_content, variable_name, key_variables, context, self
                )

            model_class = queryset.model
            template_hash = _template_hash(template_content)
            model_hash = _get_model_hash(model_class)
            # The resolved sort key is part of the key: a key that changes between
            # renders builds (and caches) its own path set (#3910).
            # A QuerySet sliced to a few rows reads a lightly-read relation per row
            # instead of prefetching it (#4326): its own cache slot.
            per_parent = light_relation_parent_bound(queryset)
            cache_key = (template_hash, variable_name, model_hash, tuple(sort_keys), per_parent)

            if cache_key in _jit_serializer_cache:
                paths_for_var, optimization = _jit_serializer_cache[cache_key]
                logger.debug(
                    "[JIT] Cache HIT for '%s' - using cached paths: %s",
                    variable_name,
                    paths_for_var,
                )
            else:
                optimization = analyze_queryset_optimization(
                    model_class, paths_for_var, per_parent_light_reads=per_parent
                )

                logger.debug(
                    "[JIT] Cache MISS for '%s' (%s) - generating serializer for paths: %s",
                    variable_name,
                    model_class.__name__,
                    paths_for_var,
                )
                if optimization:
                    logger.debug(
                        "[JIT] Query optimization: select_related=%s, prefetch_related=%s",
                        sorted(optimization.select_related),
                        sorted(optimization.prefetch_related),
                    )

                _jit_serializer_cache[cache_key] = (paths_for_var, optimization)

            # A select_related added by the JIT can conflict with an explicit
            # only()/defer() on a recursive relation. Preserve the caller's
            # projection and let Django lazily load any traversed fields.
            deferred = queryset.query.deferred_loading[0]
            if optimization and not (recursive_relation and deferred):
                queryset = optimize_queryset(queryset, optimization)

            # Try Rust serializer first, fall back to Python codegen if incomplete
            from djust._rust import serialize_queryset

            items = list(queryset)
            initial_caches = {}
            if recursive_relation:
                initial_caches = {
                    id(item): item._meta.get_field(recursive_relation).is_cached(item)
                    for item in items
                }
            result = serialize_queryset(items, paths_for_var, all_row_cap())
            if "." not in variable_name and all_methods_need_rows(model_class, paths_for_var):
                keep_rows_for_all_methods(self, variable_name, items)
            if nested_method_read:
                _keep_nested_evaluated(self, original_queryset, queryset)
            # #4241: ``{{ qs.count }}`` / ``.exists`` / ``.first`` / ``.last`` on a
            # top-level QuerySet. The rows ship as a list, which cannot answer
            # the method (``list.count`` needs an argument in Django too), so the
            # evaluated QuerySet itself goes to the render sidecar. Its
            # ``_result_cache`` is full (``items = list(queryset)`` above), so
            # ``count`` / ``exists`` answer from the fetched rows with no extra
            # query. ``first`` / ``last`` are Django's own methods and query as
            # Django does: ``last`` always, ``first`` on an unordered QuerySet. Pass
            # ``queryset`` -- the evaluated (possibly optimize_queryset-cloned)
            # object -- not the caller's unevaluated one. The method must be
            # read on the QuerySet's own name (#4258): a loop row field named
            # like a method (``{% for o in qs %}{{ o.first }}``) is filed under
            # ``qs`` in ``paths_for_var`` too, and holding the QuerySet for it
            # made ``{{ qs.query }}`` reachable through the sidecar.
            if "." not in variable_name and variable_name in queryset_method_roots(
                template_content
            ):
                keep_rows_for_all_methods(self, variable_name, queryset)

            # Check if Rust serializer captured all expected paths
            # (Rust can't access @property attributes, only model fields)
            expected_keys = expected_row_keys(paths_for_var)
            if result and len(result[0]) < expected_keys:
                # Heuristic: if the first item has fewer top-level keys than expected,
                # Rust likely can't access some paths (e.g. @property). A nullable FK
                # on item 0 could cause a false positive, but the codegen fallback is
                # correct (just slightly slower), so this is an acceptable trade-off.
                #
                # Since #2688 a path the serialization floor DENIES also lands here:
                # Rust now omits it (rather than shipping the value), so the key
                # count is short and this re-serializes through codegen. That is
                # wasted work, never a leak — codegen consults the same one gate
                # (`codegen.emittable_names`) and omits the same names. It only
                # costs anything for a template that names a denied field, which
                # is a bug in the template.

                func_name = _serializer_function_name(variable_name, template_hash)
                code = generate_serializer_code(model_class.__name__, paths_for_var, func_name)
                serializer = compile_serializer(code, func_name)
                result = [serializer(obj) for obj in items]

            if recursive_relation:
                result = _serialize_recursive_models(
                    items,
                    result,
                    recursive_relation,
                    lambda obj: self._jit_serialize_model(
                        obj, template_content, variable_name, _item=True
                    ),
                    initial_caches,
                )

            from ..config import config

            if config.get("jit_debug"):
                logger.debug(
                    "[JIT] Serialized %s %s objects for '%s'",
                    len(result),
                    queryset.model.__name__,
                    variable_name,
                )
                if result:
                    logger.debug("[JIT DEBUG] First item keys: %s", list(result[0].keys()))
            return cast(
                List[Any],
                mark_called_sort_keys(
                    result,
                    model_class,
                    template_content,
                    variable_name,
                    key_variables,
                    context,
                    self,
                ),
            )

        except Exception as e:
            # Raises (2.0); it used to log and re-serialize every row through
            # normalize_django_value, which re-ran the query and shipped every
            # concrete field instead of the ones the template reads. The cause
            # is chained, not interpolated, so no value reaches the message.
            raise RuntimeError(f"djust JIT serialization failed for {variable_name!r}") from e

    def _jit_serialize_model_list(
        self,
        items: Any,
        template_content: str,
        variable_name: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> List[Any]:
        """Serialize a ``list[Model]`` under the QuerySet contract (#2736).

        A plain list of model instances and a QuerySet of the same rows are
        the same data to a template, so they must serialize the same way.
        They did not: with no field path attributed to *variable_name* (a
        whole-object use — ``{% regroup rows by username %}``, ``{{ rows.0 }}``,
        a bridged tag walking the rows), the QuerySet path emitted the full
        field dict (``normalize_django_value``) while the list path called
        :meth:`_jit_serialize_model` per element, whose no-paths answer is the
        least-exposure IDENTITY map — right for a single ``{{ user }}``, wrong
        for a row every sink then reads a field off. Every consumer saw an
        identity-only dict; an UNSAVED row's identity is ``pk: None``, which is
        what made it look like a saved-vs-unsaved distinction.

        This is the one producer for the no-paths list case (#1646). The
        serialization floor (``_ALWAYS_EXCLUDED_FIELDS``) is applied inside
        ``normalize_django_value`` exactly as it is for a QuerySet, so a list
        is not a way past it.
        """
        recursive_relation = _recursive_queryset_relation(template_content, variable_name)
        variable_paths_map = _cached_extract_template_variables(template_content)
        paths_for_var, key_variables = split_variable_keys(
            _paths_for_variable(variable_paths_map, variable_name)
        )
        model_class = type(items[0]) if items else None
        sort_keys = tuple(resolve_variable_keys(key_variables, context, model_class, self))
        if not paths_for_var:
            if recursive_relation:
                raise ValueError("Cannot extract recursive partial model fields")
            return whole_rows_without_callable_sort_keys(
                items, template_content, variable_name, key_variables, context, self
            )
        initial_caches = {}
        if recursive_relation:
            initial_caches = {
                id(item): item._meta.get_field(recursive_relation).is_cached(item) for item in items
            }
        rows = [
            self._jit_serialize_model(
                item, template_content, variable_name, _item=True, _sort_keys=sort_keys
            )
            for item in items
        ]
        if recursive_relation:
            rows = _serialize_recursive_models(
                items,
                rows,
                recursive_relation,
                lambda obj: self._jit_serialize_model(
                    obj, template_content, variable_name, _item=True, _sort_keys=sort_keys
                ),
                initial_caches,
            )
        return cast(
            List[Any],
            mark_called_sort_keys(
                rows, model_class, template_content, variable_name, key_variables, context, self
            ),
        )

    def _jit_serialize_model(
        self,
        obj: Any,
        template_content: str,
        variable_name: str,
        *,
        _recursive_child: bool = False,
        _item: bool = False,
        _sort_keys: Tuple[str, ...] = (),
    ) -> Dict[str, Any]:
        """
        Apply JIT auto-serialization to a single Django Model instance.
        """
        try:
            relation = (
                None
                if _recursive_child
                else _recursive_queryset_relation(template_content, variable_name, single=True)
            )
            variable_paths_map = _cached_extract_template_variables(template_content)
            if variable_paths_map is None:
                if relation:
                    raise ValueError("Cannot extract recursive partial model fields")
                return cast(Dict[str, Any], normalize_django_value(obj))
            # A row of a list is serialized here one at a time: a variable sort
            # key is resolved by the list's caller, which passes the column it
            # names (``_sort_keys``). A model VALUE (not a list item) read whole
            # carries its text.
            raw_paths = _paths_for_variable(variable_paths_map, variable_name)
            paths_for_var, _ = split_variable_keys(raw_paths if _item else value_paths(raw_paths))
            if _sort_keys:
                paths_for_var = sorted(set(paths_for_var) | set(_sort_keys))
            paths_for_var = drop_callable_sort_keys(
                obj.__class__, template_content, variable_name, paths_for_var
            )

            if not paths_for_var and relation:
                raise ValueError("Cannot extract recursive partial model fields")
            if not paths_for_var:
                # Finding #19: the whole-object / not-field-referenced case
                # (e.g. ``{{ user }}`` relying on __str__, or a public attr used
                # only in handlers). Emit ONLY the safe identity subset —
                # least-exposure, since no field of the object is referenced in
                # the template. The other fallbacks (extraction
                # None, exception) still call normalize_django_value because they
                # genuinely need the data; the denylist there keeps them safe.
                # One producer for the identity map (#2322). This site DID
                # stamp `__model__`, and still disagreed with the main path
                # about key ORDER (`pk, id` here, `id, pk` there) — which
                # survives `json.dumps` and msgpack, so it is a wire-shape
                # difference between two producers of "the same" map.
                return model_identity(obj)

            model_class = obj.__class__
            template_hash = _template_hash(template_content)
            model_hash = _get_model_hash(model_class)
            # Its own slot: ``_jit_serialize_queryset`` keeps (paths,
            # optimization) under the three-part key, and a name served as a
            # QuerySet once and a model later read that tuple as a serializer.
            cache_key = (
                template_hash,
                variable_name,
                model_hash,
                "item" if _item else "model",
                _sort_keys,
            )

            if cache_key in _jit_serializer_cache:
                serializer, _ = _jit_serializer_cache[cache_key]
            else:
                func_name = _serializer_function_name(variable_name, template_hash)
                code = generate_serializer_code(model_class.__name__, paths_for_var, func_name)
                serializer = compile_serializer(code, func_name)
                _jit_serializer_cache[cache_key] = (serializer, None)

            initial_caches = {}
            if relation:
                initial_caches[id(obj)] = obj._meta.get_field(relation).is_cached(obj)
            result = cast(Dict[str, Any], serializer(obj))
            if relation:
                _serialize_recursive_models([obj], [result], relation, serializer, initial_caches)
            return result

        except Exception as e:
            # Raises (2.0) instead of falling back to normalize_django_value.
            raise RuntimeError(f"djust JIT serialization failed for {variable_name!r}") from e
