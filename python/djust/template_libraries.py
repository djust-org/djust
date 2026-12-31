"""``{% load app_tags %}`` — import the Django template library, bridge it (#2547).

Until this module the Rust parser's ``load`` arm kept the library names only
so template inheritance could re-emit the tag; nothing imported them. A
project's ``templatetags/`` modules were invisible to the Rust engine unless
re-registered by hand through ``register_tag_handler`` /
``register_django_filter``. Django's ``template_tests/test_custom.py`` is
entirely this behaviour.

How it works
------------
The parser calls :func:`load_libraries` (installed through
``_rust.register_library_loader``) with the tag's arguments, at PARSE time,
for every parse — the primary template, an ``{% include %}``d file, a
``{% load %}`` inside a ``{% block %}`` of an extended template. The loader
resolves each name the way Django's ``load`` tag does
(``defaulttags.find_library`` over the engine's library map, or
``load_from_library`` for ``{% load x from lib %}``), imports the library
with Django's own ``import_library``, and bridges every entry:

* **filters** through ``template_filters.register_django_filter`` (the #1121
  bridge; ``is_safe`` / ``needs_autoescape`` read off the callable, and the
  #2548 input-gated ``is_safe`` rule applies unchanged);
* **tags** through ONE generic handler per tag that calls the library's OWN
  compile function on a synthetic ``Parser`` / ``Token`` and renders the
  Django node it returns. djust never re-implements ``parse_bits``,
  ``SimpleNode``, ``SimpleBlockNode`` or ``InclusionNode`` — Django's code
  resolves the arguments, applies ``conditional_escape``, renders the body,
  pushes the inclusion context. Byte-equal by construction.

Two contract points the handler relies on (the Rust side of #2547):

* ``RETURNS_BINDINGS = True`` — ``render`` returns ``(output, bindings)``
  where ``bindings`` is the diff of ``ctx.dicts[-1]`` after ``node.render``.
  That is how ``{% one_param 37 as out %}``, ``{% div as d %}…{% enddiv %}``
  and every ``get_* … as x`` tag write the context: Django's node writes
  it, the diff carries it across, the renderer binds it for the siblings
  that follow. And a Python exception the handler lets through crosses
  WHOLE (``DjangoRustError::PythonException``), so Django's
  ``TemplateSyntaxError`` from ``parse_bits`` and a library's own
  ``RuntimeError`` reach the caller with their type.
* ``RESOLVE_ARG_POSITIONS = frozenset()`` — the handler receives the tag's
  operands as TOKENS (``Token.split_contents()[1:]``), never pre-resolved
  values, because Django's node resolves them itself.

``render`` also receives the renderer's ``{% autoescape %}`` policy as the
``autoescape=`` keyword (#2556) and hands it to the Django ``Context`` the
node renders on, so a ``simple_tag``'s plain-``str`` return is inserted raw
under ``{% autoescape off %}`` exactly where Django inserts it raw. That
kwarg is OPT-IN, declared by ``WANTS_AUTOESCAPE = True``: the bridge is the
only handler that needs it, because its ``mark_safe``'d return makes the
registry's own ``escape_handler_return`` — Django's ``if context.autoescape:``
for every OTHER handler — a no-op. A bare-string handler that does not
declare it keeps ``render(args, context)`` unchanged.

Every ``node.render()`` return crosses back ``mark_safe``'d. Django never
re-escapes a node's output: ``SimpleNode.render`` has already applied
``conditional_escape`` to a ``simple_tag``'s return, a ``TextNode``'s bytes
are author content, an ``InclusionNode``'s output is a rendered template.
The registry's ``escape_handler_return`` (#2379) would otherwise escape a
plain-``str`` node result a second time. This grant is Django's own stance
and does NOT extend to anything data-derived — the node's inputs were
resolved and escaped by Django's machinery inside the node.

What is refused, loudly
-----------------------
A raw ``@register.tag`` compile function that CONSUMES A BODY
(``parser.parse((...))``, ``next_token``, ``skip_past``) is probed once at
``{% load %}`` time (ADR-030, ``_wrapper_refusal``). A plain WRAPPER — one
``parser.parse(("end<name>",))`` whose node renders its body as-is — takes the
rendered-body route ``LibraryBlockTagHandler`` already provides for
``simple_block_tag``: the Rust engine renders the body and Django's node wraps
it. Any other shape is refused PER TAG, at parse time, the moment a template
uses it — a ``TemplateSyntaxError`` naming the tag, the library and the
reason — while the rest of its library (every other tag, every filter)
bridges normally. A silent partial bridge would be worse than an error. A
raw tag that builds a node from its
own token (``echo``, ``counter``) bridges fine.

Scoping
-------
Django scopes a loaded library to the template that loaded it; djust's tag
and filter registries are process-global (ADR-001), so once any parse loads
a library every later parse sees its tags, ``{% load %}`` or not — the same
divergence ``{% url %}`` and every ``register_tag_handler`` user already
has. A MISSING library is still refused at parse time with Django's exact
message. Django's own ``i18n`` / ``l10n`` / ``tz`` / ``static`` libraries ARE bridged
here, and ``cache`` is bridged through a hand-written handler (its compile
function consumes a body, which the generic bridge cannot serve). No Django
template library is unbridged today.

Engine paths (#1051)
--------------------
Both the plain backend (``DjustTemplateBackend`` → ``DjustTemplate.render``
→ ``render_template_with_dirs``) and the LiveView entry (``RustLiveView``)
parse through the one ``Template::new``, so both fire the loader. The
registration is process-global, so a library loaded by either path is
visible to the other. The backend an ``inclusion_tag`` renders its template
through travels in a ``ContextVar`` set by ``DjustTemplate.render`` — NOT
in the context dict, which is the #2516 segfault class — and the LiveView
entry, which never sets it, falls back to the project's djust backend.
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
from weakref import WeakValueDictionary

import logging
import importlib
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

from django.utils.functional import Promise

from ._mapping import mapping_items

logger = logging.getLogger(__name__)

#: Libraries that resolve but are NOT bridged: djust's own
#: ``djust.templatetags.*`` — the Rust engine already has native handlers
#: for their tags (``live_render``, ``dj_flash``, …), and ``live_tags``
#: carries a raw block tag (``colocated_hook``) that the loud refusal would
#: otherwise turn into a parse error for every sticky-child template
#: (measured: 15 suite failures).
_UNBRIDGED_PREFIXES = ("djust.templatetags.",)

#: The exception to :data:`_UNBRIDGED_PREFIXES` for a djust library with NO tags
#: (#4157): its filters bridge on ``{% load %}`` like a project library's. The
#: filters of the other ``djust.templatetags`` libraries reach the Rust engine
#: through ``bootstrap_django_filters``, which a ``{% load %}`` in an extended
#: template's child can run ahead of; ``djust_attrs`` is loaded by children
#: (the admin, auth and gallery pages), so it must not wait for it.
_DJUST_FILTER_LIBRARIES = frozenset({"djust.templatetags.djust_attrs"})

#: Modules that ship inside djust. A refusal of one of their tags is expected (#3655).
_DJUST_OWN_MODULE_PREFIX = "djust."

#: The exceptions to :data:`_UNBRIDGED_PREFIXES` (#2958): tags of djust's own
#: libraries that have NO native Rust handler, and so failed in every root
#: LiveView template with "Invalid block tag". They bridge through the generic
#: machinery below like any project library's tags — Django's own node renders
#: them, so the output is the Django engine's by construction. Only the named
#: tags bridge; the rest of the library (and its filters, which already reach
#: the Rust engine) is left exactly as before.
_DJUST_TAGS_BRIDGED: Dict[str, frozenset] = {
    "djust.templatetags.live_tags": frozenset(
        {
            "dj_activity",
            "colocated_hook",
            "live_form",
            "live_field",
            "live_errors",
            # #3044 — the same class as #2958, three more tags.
            "live_input",
            "djust_skeleton",
            "djust_track_static",
        }
    ),
    # ADR-040 — vendored-asset tags have no native Rust handler either, the
    # same class as #2958/#3044 above.
    "djust.templatetags.djust_assets": frozenset({"djust_asset", "djust_asset_url"}),
    "djust.templatetags.djust_widgets": frozenset({"djust_widget"}),
}

#: Probe arguments for djust's own bridged wrapper tags (#2958). The ADR-030
#: probe compiles a body-consuming tag once with NO arguments, and these two
#: require a name, so the probe could not tell they are plain wrappers. Keyed
#: by (module, tag): only djust's own tags get a probe argument.
_PROBE_ARGS: Dict[Tuple[str, str], List[str]] = {
    ("djust.templatetags.live_tags", "dj_activity"): ['"probe"'],
    ("djust.templatetags.live_tags", "colocated_hook"): ['"Probe"'],
    # The theming block forms (#2894). Their required positional arguments
    # are the inline tags' own: an id, a label, the tooltip text.
    ("djust.theming.templatetags.theme_components", "theme_modal_block"): ['id="probe"'],
    ("djust.theming.templatetags.theme_components", "theme_dropdown_block"): [
        'id="probe"',
        'label="Probe"',
    ],
    ("djust.theming.templatetags.theme_components", "theme_tooltip_block"): ['"Probe"'],
    ("djust.theming.templatetags.theme_components", "theme_nav_group_block"): ['"Probe"'],
}

#: module → (library, the subset of it that bridges). Cached so the SAME
#: subset object is handed back on every ``{% load %}`` and the
#: already-bridged short-cut in :func:`_bridge_library` holds (#2668).
_djust_subsets: Dict[str, Tuple[Any, Any]] = {}

#: Django's own libraries this row bridges (#2558, extended for ``static``
#: and ``cache`` in #2517). ``cache`` reaches a bespoke handler rather than the
#: generic tag bridge — see :data:`_BESPOKE_BLOCK_TAGS`.
_DJANGO_LIBRARIES_BRIDGED = frozenset(
    {
        "django.templatetags.i18n",
        "django.templatetags.l10n",
        "django.templatetags.tz",
        "django.templatetags.static",
        "django.templatetags.cache",
    }
)

#: Tags of the bridged Django libraries whose body must keep rendering in
#: Rust — native parser scope nodes (#2558, §4 of the plan). Skipped at
#: bridge time so a ``{% load i18n %}`` never installs a Python handler
#: over the native node; the parser arms are gated on the loader having
#: armed the names (``_rust.arm_scope_tags``).
_NATIVE_SCOPE_TAGS = {
    "django.templatetags.i18n": ("language",),
    "django.templatetags.l10n": ("localize",),
    "django.templatetags.tz": ("localtime", "timezone"),
}

#: Tags of a bridged Django library that already have a NATIVE Rust
#: implementation in the parser. Unlike :data:`_NATIVE_SCOPE_TAGS` these are
#: NOT armed — the parser arm exists unconditionally — they are merely skipped
#: at bridge time so ``{% load static %}`` cannot install a Python handler over
#: the native ``{% static %}``. ``_may_override`` cannot catch this on its own:
#: it consults the HANDLER REGISTRIES, and a native parser tag is in none of
#: them, so without this set the bridge would silently displace it.
_NATIVE_TAG_SKIPS = {
    "django.templatetags.static": ("static",),
}

#: Django library block tags djust implements ITSELF rather than bridging
#: (#2517). ``{% cache %}`` consumes its body with ``parser.parse(("endcache",))``,
#: so it is the refused class for the generic bridge — the synthetic parser has
#: no token stream to hand it — and unlike ``blocktranslate`` its body is not
#: DATA either: ``CacheNode`` renders a nodelist. What it actually needs is the
#: body RENDERED, which is exactly what djust's block-handler protocol delivers,
#: so the tag is a hand-written handler over Django's own cache framework.
_BESPOKE_BLOCK_TAGS = {"cache": "endcache"}

#: The raw block-consuming tags (#2558, §2 of the plan): the body is DATA —
#: the msgid Django's ``render_token_list`` builds from the SOURCE tokens —
#: and crosses to Django un-rendered through ``LibraryRawBlockTagHandler``.
_RAW_BLOCK_TAGS = frozenset({"blocktranslate", "blocktrans"})

#: Filters a Django library module bridges as LOUD refusals — a filter the
#: Rust engine structurally cannot serve raises Django's
#: ``TemplateSyntaxError`` when used instead of answering ``""``. Empty since
#: #2541: the ``tz`` three (``localtime`` / ``utc`` / ``timezone``) were the
#: only entries, refused while a datetime crossed the boundary as its ISO
#: string (#2216). A ``datetime`` now crosses as a typed ``Value::Encoded``
#: carrying the live object (#2481), the filter's ``datetimeobject`` return
#: crosses back the same way, and its ``convert_to_local_time = False`` flag
#: reaches the ``date`` filter — so they bridge verbatim, like ``l10n``'s.
_FILTER_REFUSALS: Dict[str, frozenset] = {}

#: ``Engine.default_builtins`` — the Rust natives. Never bridged as
#: ``OPTIONS['builtins']`` entries.
_DJANGO_DEFAULT_BUILTINS = frozenset(
    {
        "django.template.defaulttags",
        "django.template.defaultfilters",
        "django.template.loader_tags",
    }
)

#: Attribute stamped on an exception that came out of a bridged library (the
#: library's own code, Django's ``parse_bits``, or this loader), so
#: ``DjustTemplate.render`` passes it through WHOLE instead of re-wrapping it
#: in a bare ``Exception`` with an engine hint that would be wrong for it.
_RAISED_BY_LIBRARY = "_djust_raised_by_library"

_current_format_flags: contextvars.ContextVar[Tuple[Optional[bool], Optional[bool]]] = (
    contextvars.ContextVar("djust_template_format_flags", default=(None, None))
)

#: #3044: the Django ``RenderContext`` djust's OWN bridged tags
#: (:data:`_DJUST_TAGS_BRIDGED`) share across one render. Django gives each
#: ``Template.render`` one ``render_context``; ``{% djust_skeleton %}`` keeps
#: "style block already emitted" there, and saw a fresh one per CALL because
#: the bridge builds a new ``Context`` for every call. Set by
#: :func:`library_render_scope` around each Rust render; ``None`` (outside
#: one) keeps the per-call behaviour.
#:
#: Third-party bridged tags keep a fresh ``Context`` per call, as before
#: (#3053 review): the bridge caches ONE node per argument tuple, so a shared
#: ``render_context[node]`` would merge the state of two sites with the same
#: arguments, and of every loop iteration, which neither Django nor 1.2.0
#: does. Widening it needs per-site nodes first.
_render_scope: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "djust_library_render_context", default=None
)

_lock = threading.RLock()

#: ``OPTIONS['libraries']`` from every ``DjustTemplateBackend`` constructed in
#: this process (label → dotted path). Not cleared by :func:`reset` — the
#: backends that registered them outlive any test.
_extra_libraries: Dict[str, str] = {}

#: ``get_installed_libraries()``, computed once per process (module name →
#: dotted path). Dropped by :func:`reassert`, by
#: :func:`invalidate_installed_cache` (the hot-reload hook, #2602) and by
#: :func:`_find_library` on a miss before it refuses a name.
_installed_cache: Optional[Dict[str, str]] = None

#: Tag name → (library label, handler) for every handler this module owns.
#: The collision policy consults it: a name owned here may be re-registered
#: (last load wins); a name registered by djust itself or by a project's
#: ``register_tag_handler`` is never overridden. :func:`reassert` re-registers
#: exactly these.
_owned_tags: Dict[str, Tuple[str, Any]] = {}

#: Compile function → the handler built for it, so a re-load re-registers
#: the SAME object and a stateful node (Django's own ``CounterNode``) keeps
#: its state across parses, as Django's cached loader keeps it across
#: ``{% include %}``s.
_handlers: Dict[Any, "LibraryTagHandler"] = {}

#: Django's three default builtins as ``Library`` objects, imported once.
_default_builtins: Optional[List[Any]] = None

#: The libraries loaded so far, in load order (label → ``Library``), added to
#: every synthetic parser so a filter from one library resolves inside a tag
#: argument of another, exactly as ``Parser.add_library`` accumulates them.
_loaded: Dict[str, Any] = {}
# `{% load x from lib %}` subsets, keyed by (library label, requested names) →
# the PARENT library object they were cut from. Django's `load_from_library`
# allocates a fresh `Library()` on every call, so identity on the subset can
# never match; identity on the parent can (#2668 re-verification).
_loaded_subsets: Dict[tuple, Any] = {}
# Which library LABEL last registered each tag / filter name. Two libraries may
# register the same name (Django's own suite has two `badtag`s); a name being
# registered says nothing about WHOSE handler it is, and serving the other
# library's handler turned `test_compile_tag_error` into a scoreboard ERROR
# (#2668 ratchet, 1032 → 1031). Ownership + presence is the skip condition.
_tag_owner: Dict[str, str] = {}
_filter_owner: Dict[str, str] = {}
# Tag names a library registers that djust already provides (`_may_override`
# refused them): library LABEL → those names. The library does not own them,
# so they are not in `_tag_owner`, and `_still_bridged` must not look for the
# library's entry in the registry, because the built-in holds the name. That
# probe failed on every `{% load %}`, so the library was bridged again each
# time, logged each refusal again and moved the registry generation (N-47).
_refused_tags: Dict[str, Set[str]] = {}

#: (library label, tag name) refusals already warned about (N-47).
_warned_refused_tags: Set[Tuple[str, str, bool]] = set()


# Weak references keep node-level engine selection from extending backend lifetime.
# Preserve live engine identities if the library bridge module is reloaded.
_registry_backends: Any = globals().get("_registry_backends", WeakValueDictionary())


def _active_backend() -> Any:
    from ._rust import current_registry_namespace

    return _registry_backends.get(current_registry_namespace())


def _engine_state(name: str, default: Any) -> Any:
    backend = _active_backend()
    if backend is None:
        return default
    state = getattr(backend, "_djust_library_state", None)
    if state is None:
        state = {}
        backend._djust_library_state = state
    return state.setdefault(name, {})


# ---------------------------------------------------------------------------
# Public surface
# ---------------------------------------------------------------------------


def raised_by_library(exc: BaseException) -> bool:
    """Did ``exc`` come out of a bridged library tag or this loader?"""
    return bool(getattr(exc, _RAISED_BY_LIBRARY, False))


def localize_temporal(value: Any, use_l10n_override: Optional[bool] = None) -> str:
    """Format a typed temporal render result using the active Context flags."""
    from django.conf import settings
    from django.utils.formats import localize
    from django.utils.timezone import template_localtime

    if not settings.configured:
        return str(value)
    use_l10n, use_tz = _current_format_flags.get()
    if use_l10n_override is not None:
        use_l10n = use_l10n_override
    return str(localize(template_localtime(value, use_tz=use_tz), use_l10n=use_l10n))


@contextlib.contextmanager
def library_render_scope() -> Iterator[None]:
    """One Rust render: the bridged nodes it runs share one Django
    ``RenderContext``, as the nodes of one ``Template.render`` do (#3044).

    Nested scopes (a component or child view rendered during a render) get
    their own and restore the enclosing one on exit, as Django's
    ``RenderContext.push_state`` does per template.
    """
    from django.template.context import RenderContext

    token = _render_scope.set(RenderContext())
    try:
        yield
    finally:
        _render_scope.reset(token)


def _share_render_context(ctx: Any, shares: bool) -> None:
    """Point a bridge-built ``Context`` at the current render's
    ``RenderContext``, when ``shares`` (a djust-owned bridged tag) and a
    :func:`library_render_scope` is active."""
    if not shares:
        return
    shared = _render_scope.get()
    if shared is not None:
        ctx.render_context = shared


@contextlib.contextmanager
def rendering_with_backend(
    backend: Any, *, use_l10n: Optional[bool] = None, use_tz: Optional[bool] = None
) -> Iterator[None]:
    """Make ``backend`` the one a bridged ``inclusion_tag`` renders through
    and a ``{% load %}`` resolves against, for the duration of a render."""
    from weakref import finalize
    from ._rust import new_registry_namespace, release_registry_namespace, set_registry_namespace

    namespace = 0
    if backend is not None:
        namespace = getattr(backend, "_djust_registry_namespace", None)
        if namespace is None:
            with _lock:
                namespace = getattr(backend, "_djust_registry_namespace", None)
                if namespace is None:
                    namespace = new_registry_namespace()
                    backend._djust_registry_namespace = namespace
                    _registry_backends[namespace] = backend
                    finalize(backend, release_registry_namespace, namespace)
    if backend is not None:
        _registry_backends[namespace] = backend
    previous_namespace = set_registry_namespace(namespace)
    flags_token = _current_format_flags.set((use_l10n, use_tz))
    try:
        with library_render_scope():
            yield
    finally:
        _current_format_flags.reset(flags_token)
        set_registry_namespace(previous_namespace)


def install_loader() -> bool:
    """Install :func:`load_libraries` as the parser's ``{% load %}`` hook.

    Idempotent. Always ``True`` since the extension is required (2.0).
    """
    from djust._rust import register_library_loader

    register_library_loader(load_libraries)
    return True


def translate_msgid(msgid: str) -> str:
    """The ``_("…")`` translator (#2558): the callable ``install_translator``
    registers, module-level so a caller that re-asserts it (the filter-parity
    differential's entry-point ledger) registers the SAME object rather than
    a copy that could drift (#1646).

    Receives the %-DOUBLED msgid and returns the string the ACTIVE language
    renders — read per RENDER, on the render thread, which is the issue's
    "no registration-time capture" requirement: gettext resolves
    ``translation.get_language()`` live. ``mark_safe`` on the msgid keeps
    Django's ``SafeData``-preserving ``gettext`` path (``trans_real.py:387-388``)
    — a quoted literal translates to raw bytes exactly as ``{{ _("<") }}`` must
    render ``<``.
    """
    from django.utils import translation
    from django.utils.safestring import mark_safe

    return str(translation.gettext(mark_safe(msgid)))


def resolve_date_format(name: str, index: Optional[int] = None) -> str:
    """Resolve format settings or localized date-part dictionaries."""
    from django.utils import dates, formats

    if index is None:
        return str(formats.get_format(name))
    tables = {
        "D": dates.WEEKDAYS_ABBR,
        "l": dates.WEEKDAYS,
        "F": dates.MONTHS,
        "E": dates.MONTHS_ALT,
        "M": dates.MONTHS_3,
        "b": dates.MONTHS_3,
        "N": dates.MONTHS_AP,
    }
    value = str(tables[name][index])
    return value.title() if name == "M" else value


def resolve_default_timezone() -> str:
    """Naive datetimes use the project default, even inside an active zone."""
    from django.utils.timezone import get_default_timezone_name

    return get_default_timezone_name()


def install_translator() -> bool:
    """Install the translation and date-format hooks for the active language.

    Idempotent. Always ``True`` since the extension is required (2.0).
    """
    from djust._rust import register_translator

    register_translator(translate_msgid, resolve_date_format, resolve_default_timezone)
    return True


def register_backend_libraries(libraries: Dict[str, str], builtins: List[str]) -> None:
    """A ``DjustTemplateBackend``'s ``OPTIONS['libraries']`` / ``['builtins']``.

    ``libraries`` extend the ``{% load %}`` name map for every render in the
    process (they are process-global like everything else here);
    ``builtins`` are imported and bridged NOW, so their tags and filters
    need no ``{% load %}`` — Django's meaning for both. Django's own three
    default builtins are skipped: they are the Rust natives.
    """
    with _lock:
        _extra_libraries.update(libraries)
        for path in builtins:
            if path in _DJANGO_DEFAULT_BUILTINS:
                continue
            from django.template.library import import_library

            _bridge_library(path, import_library(path))


def load_libraries(args: List[str]) -> None:
    """The ``{% load %}`` hook: Django's ``defaulttags.load``, minus the parser.

    ``args`` are the tag's arguments as written. Mirrors Django's branch
    exactly: ``{% load x y from lib %}`` when there are at least three
    arguments and the penultimate one is ``from`` (Django: ``len(bits) >= 4
    and bits[-2] == "from"`` over ``bits = ["load", *args]``), otherwise
    every argument is a library name — so ``{% load from testtags %}`` and
    ``{% load echo from %}`` fail with Django's own messages.
    """
    from django.template.defaulttags import load_from_library

    bits = ["load", *args]
    try:
        with _lock:
            if len(bits) >= 4 and bits[-2] == "from":
                name = bits[-1]
                library = _find_library(name)
                key = (name, tuple(sorted(bits[1:-2])))
                if _engine_state("_loaded_subsets", _loaded_subsets).get(
                    key
                ) is library and _still_bridged(
                    name, load_from_library(library, name, bits[1:-2]), _library_module(library)
                ):
                    # Same parent, same names: every tag is already bridged.
                    # Re-bridging bumped the registry generation on every
                    # parse and demoted `_loaded[name]` to the subset.
                    return
                subset = load_from_library(library, name, bits[1:-2])
                parent_entry = _engine_state("_loaded", _loaded).get(name)
                _bridge_library(name, subset)
                _engine_state("_loaded_subsets", _loaded_subsets)[key] = library
                if parent_entry is not None:
                    # Keep the FULL library as the label's entry — a later plain
                    # `{% load name %}` must still be a no-op, not a re-bridge.
                    _engine_state("_loaded", _loaded)[name] = parent_entry
            else:
                for name in bits[1:]:
                    _bridge_library(name, _find_library(name))
    except BaseException as exc:
        _stamp(exc)
        raise


def reassert() -> None:
    """Re-register every bridged tag with the Rust registries (the #1928
    re-assert pattern; ``djust.test_isolation`` runs it before each test).

    A test that calls ``clear_tag_handlers()`` / ``clear_block_tag_handlers()``
    leaves every ``{% load %}``-bridged tag gone for the rest of the worker —
    and the Rust ``TEMPLATE_CACHE`` is keyed by SOURCE, so a template parsed
    while the tags were registered is served from cache with ``CustomTag``
    nodes that no longer resolve, and its ``{% load %}`` never runs again.
    Re-asserting the SAME handler objects restores every cached template.
    Also drops the installed-library cache so a newly installed app is seen.
    Nothing is unregistered: the registries are process-global by design.
    """
    global _installed_cache
    with _lock:
        _installed_cache = None
        from djust._rust import (
            register_block_tag_handler,
            register_raw_block_tag_handler,
            register_tag_handler,
            unregister_block_tag_handler,
            unregister_tag_handler,
        )

        for name, (_label, handler) in list(_engine_state("_owned_tags", _owned_tags).items()):
            if isinstance(handler, LibraryRawBlockTagHandler):
                register_raw_block_tag_handler(name, handler.end_name, handler)
                unregister_tag_handler(name)
                unregister_block_tag_handler(name)
            elif isinstance(handler, LibraryBlockTagHandler):
                register_block_tag_handler(name, handler.end_name, handler)
                unregister_tag_handler(name)
            elif name in _BESPOKE_BLOCK_TAGS:
                # The SAME dispatch `_bridge_bespoke_block_tag` made (#1646).
                # A bespoke handler is its own class, so neither `isinstance`
                # arm above matches it and it fell to the inline branch: `cache`
                # was re-registered as an INLINE tag and its block handler
                # unregistered, so `{% cache %}…{% endcache %}` stopped parsing
                # as a block for the rest of the worker. Silent until #2658 —
                # `CacheTagHandler` had a `render` the inline registry accepted;
                # once it became a two-phase `LAZY_BODY` handler with no
                # `render`, the same line raised `TypeError` out of `reassert`
                # and took test isolation with it.
                register_block_tag_handler(name, _BESPOKE_BLOCK_TAGS[name], handler)
                unregister_tag_handler(name)
            else:
                register_tag_handler(name, handler)
                unregister_block_tag_handler(name)


def owned_tags() -> Dict[str, str]:
    """Tag name → library label for every tag this module registered."""
    return {
        name: label for name, (label, _handler) in _engine_state("_owned_tags", _owned_tags).items()
    }


def invalidate_installed_cache() -> None:
    """Forget the ``get_installed_libraries()`` scan so the next ``{% load %}``
    re-walks every app's ``templatetags/`` package (#2602).

    Called by the hot-reload change dispatcher (``djust.enable_hot_reload``)
    whenever a ``.py`` file changes, and by :func:`_find_library` itself on a
    miss. Also drops importlib's directory-listing caches: a module file
    created after the package's ``FileFinder`` listed the directory is
    otherwise invisible to ``import_module`` until the listing expires.
    """
    global _installed_cache
    with _lock:
        _installed_cache = None
    importlib.invalidate_caches()


# ---------------------------------------------------------------------------
# Resolution: which libraries does ``{% load %}`` know?
# ---------------------------------------------------------------------------


def _library_map() -> Dict[str, Any]:
    """Label → dotted path or ``Library``, the way Django's ``Engine`` sees it.

    A real ``django.template.engine.Engine`` as the current backend (the
    #2517 scoreboard adapter) contributes EXACTLY its ``template_libraries``
    — Django parity, including the sorted "Must be one of" list. Otherwise
    (``DjustTemplateBackend``, the LiveView entry) the map is what
    ``DjangoTemplates`` builds: ``get_installed_libraries()`` plus the
    current backend's ``OPTIONS['libraries']``. The bare LiveView entry
    retains the process-wide library registrations when no backend is active.
    """
    global _installed_cache
    backend = _active_backend()
    try:
        from django.template.engine import Engine
    except ImportError:  # pragma: no cover — Django is a hard dependency
        Engine = ()  # type: ignore[assignment]
    if isinstance(backend, Engine):
        return dict(backend.template_libraries)
    if _installed_cache is None:
        from django.template.backends.django import get_installed_libraries

        _installed_cache = dict(get_installed_libraries())
    known: Dict[str, Any] = dict(_installed_cache)
    if backend is None:
        # The bare LiveView entry has no backend configuration of its own.
        known.update(_extra_libraries)
    else:
        known.update(getattr(backend, "template_libraries", None) or {})
    return known


def _find_library(name: str) -> Any:
    """Django's ``defaulttags.find_library``, over :func:`_library_map`."""
    from django.template import TemplateSyntaxError
    from django.template.library import Library, import_library

    known = _library_map()
    if name not in known and _installed_cache is not None:
        # #2602: the installed-library scan is warmed once per process, so a
        # ``templatetags/`` module added while the dev server runs is a miss
        # forever. Re-scan ONCE before refusing — a genuine miss costs one
        # extra ``get_installed_libraries()`` walk on a path that raises anyway.
        invalidate_installed_cache()
        known = _library_map()
    try:
        entry = known[name]
    except KeyError:
        raise TemplateSyntaxError(
            "'%s' is not a registered tag library. Must be one of:\n%s"
            % (name, "\n".join(sorted(known)))
        ) from None
    if isinstance(entry, Library):
        return entry
    # ``InvalidTemplateLibrary`` crosses whole, as it does from
    # ``Engine.__init__`` on Django.
    return import_library(entry)


# ---------------------------------------------------------------------------
# Bridging: one library → the Rust registries
# ---------------------------------------------------------------------------


def _entry_module(fn: Any) -> str:
    """The module one tag's compile function or one filter was defined in."""
    return str(getattr(fn, "__module__", None) or "")


def _library_modules(library: Any) -> FrozenSet[str]:
    """Every module a ``Library``'s tags and filters were defined in."""
    return frozenset(
        module
        for mapping in (getattr(library, "tags", {}), getattr(library, "filters", {}))
        for module in map(_entry_module, mapping.values())
        if module
    )


def _library_module(library: Any) -> str:
    """The module a ``Library`` is keyed on in the module-keyed tables
    (``_UNBRIDGED_PREFIXES``, ``_DJUST_TAGS_BRIDGED``, ``_NATIVE_SCOPE_TAGS``, …).

    The one module EVERY entry was defined in, ``""`` otherwise (an empty library,
    or one spread over several modules such as ``djust_components``): no table is
    keyed on such a library, and it bridges like any other. It used to be the
    module of the first-registered entry, which made a multi-module library's
    policy depend on the import order of its sub-modules, and let one
    re-exported function decide for a whole third-party library (#3668).
    """
    modules = _library_modules(library)
    return next(iter(modules)) if len(modules) == 1 else ""


def _library_identity(library: Any) -> str:
    """What makes two ``Library`` objects the same definition: the modules their
    entries come from, in a fixed order. Equal to :func:`_library_module` for a
    library defined in one module."""
    return "|".join(sorted(_library_modules(library)))


#: ``(label, module) -> (library, registry generation, owner map)`` of the last
#: positive :func:`_still_bridged` answer (#4363). Every registration,
#: unregistration and clear moves the Rust registry generation, so while it and
#: the active engine's owner map are unchanged, the answer is unchanged: the
#: probes (206 tags for ``djust_components``, ~0.2 ms) run once per change, not
#: on every ``{% load %}`` of an already-loaded library.
_bridged_at: Dict[Tuple[str, str, FrozenSet[str], FrozenSet[str]], Tuple[Any, int, Any]] = {}


def _still_bridged(label: str, library: Any, module: str) -> bool:
    """Every tag and filter this library bridges is still registered.

    Cheap registry probes, one per name. This — not `_loaded` — is the truth
    about registration state: anything may `clear_*_handlers()` (test
    isolation does) and `_loaded` would not know. A positive answer is
    remembered for the registry generation it was found at (#4363).
    """
    from djust._rust import registry_generation

    generation = registry_generation()
    owners = _engine_state("_tag_owner", _tag_owner)
    # ``{% load x from lib %}`` builds a new subset ``Library`` on every call:
    # keyed by its names, and the same definitions (equal entry dicts) count.
    key = (label, module, frozenset(library.tags), frozenset(library.filters))
    seen = _bridged_at.get(key)
    if (
        seen is not None
        and seen[1] == generation
        and seen[2] is owners
        and (
            seen[0] is library
            or (seen[0].tags == library.tags and seen[0].filters == library.filters)
        )
    ):
        return True
    if _probe_still_bridged(label, library, module):
        if len(_bridged_at) >= 1024:
            _bridged_at.clear()
        _bridged_at[key] = (library, generation, owners)
        return True
    return False


def _probe_still_bridged(label: str, library: Any, module: str) -> bool:
    """:func:`_still_bridged` without the memo: one registry probe per name."""
    from djust._rust import registry_entry_is_local

    native = tuple(_NATIVE_SCOPE_TAGS.get(module, ())) + tuple(_NATIVE_TAG_SKIPS.get(module, ()))
    refused_tags = _engine_state("_refused_tags", _refused_tags).get(label, ())
    for name in library.tags:
        if name in native:
            continue
        if name in refused_tags:
            if _may_override(name):
                return False  # the built-in is gone: bridge the library's version
            continue  # still djust's: the library's version is not bridged (N-47)
        if _engine_state("_tag_owner", _tag_owner).get(name) != label:
            return False  # another library registered this name since
        if name in _RAW_BLOCK_TAGS:
            ok = registry_entry_is_local(name, "raw")
        elif name in _BESPOKE_BLOCK_TAGS:
            ok = registry_entry_is_local(name, "block")
        else:
            ok = registry_entry_is_local(name, "tag") or registry_entry_is_local(name, "block")
        if not ok:
            return False
    refused = refused_filters(module)
    return all(
        _engine_state("_filter_owner", _filter_owner).get(name) == label
        and registry_entry_is_local(name, "filter")
        for name in library.filters
        if name not in refused
    )


def _bridge_library(label: str, library: Any) -> None:
    """Register every filter and tag of ``library`` with the Rust engine."""
    module = _library_module(library)
    if module.startswith(_UNBRIDGED_PREFIXES) and module not in _DJUST_FILTER_LIBRARIES:
        allowed = _DJUST_TAGS_BRIDGED.get(module)
        if not allowed:
            return
        library = _djust_subset(module, library, allowed)
    if module.startswith("django.templatetags.") and module not in _DJANGO_LIBRARIES_BRIDGED:
        # ``{% load static %}`` resolves and parses as it did before this
        # module existed; Django's other libraries are still separate rows.
        return
    if _engine_state("_loaded", _loaded).get(label) is library and _still_bridged(
        label, library, module
    ):
        # Already bridged, same library object, and every registration is
        # still in place: re-registering every tag on every `{% load %}`
        # bumped the registry generation DURING the parse, so a template
        # loading a tag-bearing library never hit the template cache and
        # invalidated everyone else's entry (#2668 review). The second
        # condition is what makes this safe under `clear_*_handlers()` —
        # `_loaded` alone said "bridged" after a test cleared the registry,
        # and `{% cache %}` lost its `endcache`.
        return
    from .template_filters import bridge_library_filters

    _note_shared_names(label, library)
    _arm_scope_tags(module)
    bridge_library_filters(library, refuse=refused_filters(module))
    native = tuple(_NATIVE_SCOPE_TAGS.get(module, ())) + tuple(_NATIVE_TAG_SKIPS.get(module, ()))
    refused_tags = _engine_state("_refused_tags", _refused_tags).setdefault(label, set())
    for name, compile_func in library.tags.items():
        if name in _RAW_BLOCK_TAGS:
            bridged = _bridge_raw_block_tag(label, name, compile_func)
        elif name in _BESPOKE_BLOCK_TAGS:
            bridged = _bridge_bespoke_block_tag(label, name)
        elif name in native:
            continue
        else:
            bridged = _bridge_tag(label, name, compile_func)
        if bridged:
            refused_tags.discard(name)
            _engine_state("_tag_owner", _tag_owner)[name] = label
        else:
            refused_tags.add(name)
    if module in _DJUST_TAGS_BRIDGED:
        # djust's own bridged tags share one RenderContext per render (#3044).
        owned = _engine_state("_owned_tags", _owned_tags)
        for name in library.tags:
            entry = owned.get(name)
            if entry is not None and entry[0] == label:
                entry[1].shares_render_context = True
    refused = refused_filters(module)
    for name in library.filters:
        if name not in refused:
            _engine_state("_filter_owner", _filter_owner)[name] = label
    _engine_state("_loaded", _loaded)[label] = library


#: (kind, name, the two library modules) already warned about (N-38).
_warned_shared_names: Set[Tuple[str, str, FrozenSet[str]]] = set()


def _note_shared_names(label: str, library: Any) -> None:
    """Warn once per tag or filter name this library takes from another one.

    Django scopes ``{% load %}`` to the template; the Rust engine keeps one
    registry for the process. Two libraries that register one name take it
    from each other on every ``{% load %}`` of either: the library is bridged
    again, the registry generation moves, and every parsed template is dropped
    and parsed again on its next render. Which version a template gets depends
    on which library loaded last. ``manage.py check`` reports every such name
    up front (``djust.T026``, :func:`shared_library_names`).
    """
    loaded = _engine_state("_loaded", _loaded)
    identity = _library_identity(library)
    for kind, names, owners in (
        ("tag", library.tags, _engine_state("_tag_owner", _tag_owner)),
        ("filter", library.filters, _engine_state("_filter_owner", _filter_owner)),
    ):
        for name in names:
            previous = owners.get(name)
            if previous is None or previous == label:
                continue
            other = _library_identity(loaded[previous]) if previous in loaded else ""
            if other == identity:
                continue  # one library under two labels: the same definition
            key = (kind, name, frozenset((other or previous, identity)))
            if key in _warned_shared_names:
                continue
            _warned_shared_names.add(key)
            logger.warning(
                "Template libraries '%s' and '%s' both register the %s '%s'. djust's "
                "template engine has one registry for the process, so each load of "
                "either library takes the name from the other and every cached "
                "template is parsed again, and a template gets whichever version "
                "loaded last. Give the name to one library (manage.py check "
                "reports these as djust.T026).",
                previous,
                label,
                kind,
                name,
            )


def shared_library_names(
    labels: Optional[Iterable[str]] = None,
) -> List[Tuple[str, str, Tuple[str, ...]]]:
    """Every tag or filter name two bridged template libraries register.

    ``(kind, name, labels)`` with ``kind`` ``"tag"`` or ``"filter"`` and the
    ``{% load %}`` labels of the libraries (one per module, so a module
    installed under two labels is one library), sorted, for ``djust.T026``.
    Only libraries ``{% load %}`` bridges into the Rust engine count, minus
    the names it does not bridge (native tags, refused filters). With
    ``labels``, only those libraries are compared (the ones a project's
    templates load).
    """
    from django.template.library import Library, import_library

    by_name: Dict[Tuple[str, str], Dict[str, str]] = {}
    known = _library_map()
    wanted = set(known) if labels is None else set(labels) & set(known)
    for label in sorted(wanted):
        entry = known[label]
        try:
            library = entry if isinstance(entry, Library) else import_library(entry)
        except Exception:  # noqa: BLE001 — a broken library is another check's concern
            logger.debug("Template library '%s' could not be imported", label)
            continue
        module = _library_module(library)
        identity = _library_identity(library)
        if not identity:
            continue
        if module.startswith(_UNBRIDGED_PREFIXES):
            allowed = _DJUST_TAGS_BRIDGED.get(module)
            if not allowed:
                continue
            library = _djust_subset(module, library, allowed)
        if module.startswith("django.templatetags.") and module not in _DJANGO_LIBRARIES_BRIDGED:
            continue
        native = set(_NATIVE_SCOPE_TAGS.get(module, ())) | set(_NATIVE_TAG_SKIPS.get(module, ()))
        refused = refused_filters(module)
        for name in library.tags:
            if name not in native:
                by_name.setdefault(("tag", name), {}).setdefault(identity, label)
        for name in library.filters:
            if name not in refused:
                by_name.setdefault(("filter", name), {}).setdefault(identity, label)
    return sorted(
        (kind, name, tuple(sorted(modules.values())))
        for (kind, name), modules in by_name.items()
        if len(modules) > 1
    )


def _djust_subset(module: str, library: Any, allowed: frozenset) -> Any:
    """The part of a djust library that bridges (#2958): its ``allowed`` tags,
    no filters. One subset object per library object."""
    cached = _djust_subsets.get(module)
    if cached is not None and cached[0] is library:
        return cached[1]
    from django.template.library import Library

    subset = Library()
    subset.tags = {name: fn for name, fn in library.tags.items() if name in allowed}
    _djust_subsets[module] = (library, subset)
    return subset


def refused_filters(module: str) -> frozenset:
    """The filters ``{% load %}`` bridges as LOUD refusals for ``module``
    (#2216 / #2558) — none today (#2541, see :data:`_FILTER_REFUSALS`). One
    producer, so the generator that lists them
    (``scripts/generate-template-backend-lists.py``) reads the same answer
    :func:`_bridge_library` applies (#1646)."""
    return _FILTER_REFUSALS.get(module, frozenset())


def _arm_scope_tags(module: str) -> None:
    """Arm the parser's native scope nodes for a bridged library (#2558)."""
    names = _NATIVE_SCOPE_TAGS.get(module)
    if not names:
        return
    from djust._rust import arm_scope_tags

    arm_scope_tags(list(names))


def _bridge_raw_block_tag(label: str, name: str, compile_func: Callable[..., Any]) -> bool:
    """Register a raw block-consuming tag through the raw-body kind (#2558).

    The collision policy is the SAME ``_may_override`` rule the inline
    registry applies — a name djust itself owns is never displaced.

    ``blocktranslate`` and ``blocktrans`` share ONE compile function, so the
    ``_handlers`` dedup the inline path uses would give both names the FIRST
    handler's ``end_name`` — ``{% blocktranslate %}`` hunting for
    ``{% endblocktrans %}`` (measured in this row's first pass). A
    raw-block handler is per-NAME by construction: one is minted per name
    even when the compile function is shared.
    """
    if not _may_override(name):
        _warn_refused(label, name, compile_func)
        return False
    from djust._rust import register_raw_block_tag_handler, unregister_tag_handler

    handler = _engine_state("_handlers", _handlers).get(compile_func)
    if not isinstance(handler, LibraryRawBlockTagHandler) or handler.end_name != "end" + name:
        handler = LibraryRawBlockTagHandler(label, name, compile_func)
        _engine_state("_handlers", _handlers)[compile_func] = handler
    register_raw_block_tag_handler(name, handler.end_name, handler)
    unregister_tag_handler(name)
    _engine_state("_owned_tags", _owned_tags)[name] = (label, handler)
    return True


def _bridge_tag(label: str, name: str, compile_func: Callable[..., Any]) -> bool:
    """Register one library tag; ``False`` when djust already provides the name."""
    kind = _classify(compile_func)
    if not _may_override(name):
        _warn_refused(label, name, compile_func)
        return False
    from djust._rust import (
        register_block_tag_handler,
        register_tag_handler,
        unregister_block_tag_handler,
        unregister_tag_handler,
    )

    handler = _engine_state("_handlers", _handlers).get(compile_func)
    if kind == "simple_block_tag":
        # Per-NAME, not per-compile-function (#2558): decorator aliases
        # (`@register.simple_block_tag` + `@register.tag("other")`) share one
        # compile function but each name needs its own end tag/token, exactly
        # as the raw-block kind below needs its own end_name.
        if not isinstance(handler, LibraryBlockTagHandler) or handler.name != name:
            handler = LibraryBlockTagHandler(label, name, compile_func)
            _engine_state("_handlers", _handlers)[compile_func] = handler
        register_block_tag_handler(name, handler.end_name, handler)
        unregister_tag_handler(name)
    elif kind == "raw" and _consumes_body(compile_func):
        # A body-consuming raw tag (ADR-030). A WRAPPER — one
        # `parser.parse(("end<name>",))` whose node renders its body as-is —
        # consumes exactly the token stream the simple_block_tag bridge
        # supplies, so it is routed through `LibraryBlockTagHandler`: the Rust
        # engine renders the body (VDOM identity, native tags and filters all
        # kept), and Django's own node wraps it. Anything else is refused per
        # TAG, at parse time, the moment a template uses it — the rest of the
        # library bridges normally — and the message names the reason. The
        # Rust parser reads `REFUSE_AT_PARSE` and raises Django's
        # `TemplateSyntaxError`.
        probe_args = _PROBE_ARGS.get((_entry_module(compile_func), name), [])
        reason = _wrapper_refusal(name, compile_func, probe_args)
        if reason is None:
            if not isinstance(handler, LibraryBlockTagHandler) or handler.name != name:
                handler = LibraryBlockTagHandler(label, name, compile_func)
                _engine_state("_handlers", _handlers)[compile_func] = handler
            register_block_tag_handler(name, handler.end_name, handler)
            unregister_tag_handler(name)
        else:
            if not isinstance(handler, RefusedTagHandler) or handler.name != name:
                handler = RefusedTagHandler(label, name, reason)
                _engine_state("_handlers", _handlers)[compile_func] = handler
            register_tag_handler(name, handler)
            unregister_block_tag_handler(name)
    else:
        # Per-NAME, not per-compile-function (#2558): `translate`/`trans` are
        # one compile function registered under two names, and Django's
        # `do_translate` quotes `bits[0]` — the ACTUAL tag spelling — in
        # every syntax error. A handler shared across names raised
        # "'trans' takes at least one argument" for `{% translate %}` (6
        # suite cells). The per-(name, args) node cache inside the handler
        # already keys on the name, so this widens nothing.
        if handler is None or isinstance(handler, LibraryBlockTagHandler) or handler.name != name:
            handler = LibraryTagHandler(label, name, compile_func)
            _engine_state("_handlers", _handlers)[compile_func] = handler
        register_tag_handler(name, handler)
        unregister_block_tag_handler(name)
    _engine_state("_owned_tags", _owned_tags)[name] = (label, handler)
    return True


def _warn_refused(label: str, name: str, compile_func: Optional[Callable[..., Any]] = None) -> None:
    """Warn once per process that ``label``'s ``name`` tag is not bridged.

    A library that ships inside djust (``djust.components.templatetags``,
    ``djust.theming.templatetags``) meeting djust's own native handler is a design
    choice, not a collision anyone can act on: it is logged at DEBUG, so the ~200 of
    them do not bury a real clash with a third-party library (#3655). The refusal
    itself is unchanged.

    Whose tag it is comes from ``compile_func``'s own module — the tag being
    refused — not from the library's other entries, so neither the order a
    library registered its tags in nor one re-exported function decides it
    (#3668). A tag with no compile function here (a Django bespoke tag) is
    Django's, never djust's.
    """
    # Keyed on whether the tag is djust's own as well, so a DEBUG-level refusal of
    # one engine's djust library never hides a real clash that another engine's
    # library of the same label (not djust's) has with the same tag.
    own = _entry_module(compile_func).startswith(_DJUST_OWN_MODULE_PREFIX)
    if (label, name, own) in _warned_refused_tags:
        return
    _warned_refused_tags.add((label, name, own))
    if own:
        logger.debug(
            "djust's own template library '%s' registers tag '%s', which djust already "
            "provides natively; the native handler is used.",
            label,
            name,
        )
        return
    logger.warning(
        "Template library '%s' registers tag '%s', which djust already provides; "
        "the library's version is not bridged (the built-in wins process-wide).",
        label,
        name,
    )


def _may_override(name: str) -> bool:
    """Collision policy: never displace a handler this module does not own."""
    if name in _engine_state("_owned_tags", _owned_tags) or name in _owned_tags:
        return True
    from djust._rust import (
        has_assign_tag_handler,
        has_block_tag_handler,
        has_raw_block_tag_handler,
        has_tag_handler,
    )

    return not (
        has_tag_handler(name)
        or has_block_tag_handler(name)
        or has_assign_tag_handler(name)
        # The raw-block registry is a fourth, separate one (``tabs`` and
        # ``split_pane`` live only there): without it a library could displace a
        # djust raw-block handler, and the native tag counted as the library's (#3668).
        or has_raw_block_tag_handler(name)
    )


#: The ``__code__.co_qualname`` of Django's three decorator-made compile
#: functions. ``@wraps(func)`` copies the USER function's ``__qualname__``
#: onto ``compile_func`` (so ``compile_func.__qualname__`` is useless), but
#: the code object's qualname is the closure's own and survives.
_KIND_BY_CODE_QUALNAME = {
    "Library.simple_tag.<locals>.dec.<locals>.compile_func": "simple_tag",
    "Library.simple_block_tag.<locals>.dec.<locals>.compile_func": "simple_block_tag",
    "Library.inclusion_tag.<locals>.dec.<locals>.compile_func": "inclusion_tag",
}


def _classify(compile_func: Callable[..., Any]) -> str:
    """``simple_tag`` / ``simple_block_tag`` / ``inclusion_tag`` / ``raw``.

    Reads the compile function's code-object qualname (Python ≥ 3.11); on
    an older interpreter falls back to the closure's free variables
    (``end_name`` only exists in ``simple_block_tag``'s, ``filename`` only
    in ``inclusion_tag``'s). ``test_load_imports_django_libraries_2547`` pins
    both against the installed Django so a rename fails loudly rather than
    silently reclassifying every tag as raw.
    """
    code = getattr(compile_func, "__code__", None)
    if code is None:
        return "raw"
    qualname = getattr(code, "co_qualname", None)
    if qualname is not None:
        return _KIND_BY_CODE_QUALNAME.get(qualname, "raw")
    if code.co_name != "compile_func" or not getattr(compile_func, "__closure__", None):
        return "raw"
    free = set(code.co_freevars)
    if "end_name" in free:
        return "simple_block_tag"
    if "filename" in free:
        return "inclusion_tag"
    if "takes_context" in free and "params" in free:
        return "simple_tag"
    return "raw"


def _binds_only_as_var(compile_func: Callable[..., Any]) -> bool:
    """Can this tag write the context ONLY through its ``as <name>`` operand?

    True for a ``simple_tag`` or ``inclusion_tag`` whose function does not
    take the context (Django's ``SimpleNode`` binds just ``target_var``; an
    ``InclusionNode`` renders into a fresh context). Anything that cannot be
    proven — a raw node, ``takes_context=True``, an unreadable closure —
    answers False, the safe reading for the partial renderer (#4124).
    """
    if _classify(compile_func) not in ("simple_tag", "inclusion_tag"):
        return False
    code = getattr(compile_func, "__code__", None)
    closure = getattr(compile_func, "__closure__", None)
    if code is None or not closure or "takes_context" not in code.co_freevars:
        return False
    try:
        takes_context = closure[code.co_freevars.index("takes_context")].cell_contents
    except (ValueError, IndexError):
        return False
    return not takes_context


#: Anything in a raw compile function's source that reads the token stream.
_BODY_CONSUMERS = ("parser.parse(", ".parse((", "next_token(", "skip_past(", "parse_until")


def _consumes_body(compile_func: Callable[..., Any]) -> bool:
    """Does a raw compile function read past its own token?"""
    try:
        source = inspect.getsource(compile_func)
    except (OSError, TypeError):
        return False
    return any(marker in source for marker in _BODY_CONSUMERS)


#: The body every wrapper probe compiles against. Any text works; this one
#: cannot occur in a tag's own markup by accident.
_PROBE_BODY = "djust-wrapper-probe-body"


class _ProbeLenientDict(dict):
    """A context layer that answers every lookup with ``""`` so a wrapper that
    reads ``context["name"]`` at render time is probed rather than refused."""

    def __contains__(self, key: Any) -> bool:
        return True

    def __getitem__(self, key: Any) -> Any:
        return dict.get(self, key, "")


class _ProbeSentinel:
    """Planted in the compiled node's nodelist: records the context the body
    is rendered in. ``must_be_first`` mirrors ``Node``'s attribute so
    ``NodeList`` treats it as a node."""

    must_be_first = False
    child_nodelists: Tuple[str, ...] = ()

    def __init__(self, visible: set) -> None:
        self.visible = visible  # keys the probe context exposes at the top level
        self.rendered = False
        self.autoescape: Optional[bool] = None
        self.pushed: set = set()

    def render_annotated(self, context: Any) -> str:
        return self.render(context)

    def render(self, context: Any) -> str:
        self.rendered = True
        self.autoescape = context.autoescape
        # Anything visible that the probe did not put there was pushed by the
        # wrapper around its body — Django's body would see it, ours cannot.
        for layer in context.dicts:
            if not isinstance(layer, _ProbeLenientDict):
                self.pushed.update(k for k in layer if k not in self.visible)
        return ""

    def get_nodes_by_type(self, nodetype: Any) -> list:
        return []


def _plant_sentinel(node: Any, visible: set) -> Optional[_ProbeSentinel]:
    """Append a sentinel to every ``NodeList`` the compiled node holds."""
    from django.template.base import NodeList

    sentinel = _ProbeSentinel(visible)
    found = False
    for value in list(vars(node).values()):
        if isinstance(value, NodeList):
            value.append(sentinel)
            found = True
    return sentinel if found else None


def _segments_reason(calls: List[Tuple[str, ...]], end_name: str) -> str:
    return "it parses more than one body segment (it stops first at %s rather than %r)" % (
        calls[0],
        end_name,
    )


def _wrapper_refusal(
    name: str, compile_func: Callable[..., Any], probe_args: Optional[List[str]] = None
) -> Optional[str]:
    """Why a body-consuming raw tag cannot take the rendered-body route, or
    ``None`` when it can (ADR-030 D1).

    The tag is compiled once, at registration, against the exact stream
    ``LibraryBlockTagHandler`` will hand it — ``[TEXT(body), BLOCK(end<name>)]``
    — with ``parser.parse`` counted, then rendered once with a sentinel
    planted in its nodelist. It is a wrapper when: it made exactly one
    ``parse`` call stopping at ``end<name>``; its node rendered the body;
    and it rendered it in the SAME context it received — no pushed variables,
    same ``autoescape``. The last condition is what the bridge cannot honour
    (the Rust engine renders the body before the node runs), so a node that
    does ``with context.push(x=...)`` around its body would diverge from
    Django silently; it is refused instead. ``split_pane`` (an intermediate
    ``{% pane %}``) fails the first test; ``tabs`` (which keeps only
    ``TabNode`` children) never renders the sentinel. Behavioural, so
    ``inspect.getsource`` limitations do not apply.

    Two limits, documented in ``docs/TEMPLATE_BACKEND.md``: the probe runs
    the tag's compile and render once at ``{% load %}`` time, so a render
    with side effects fires once with a probe context; and a compile function
    that raises without arguments cannot be probed and stays refused —
    unless it is one of djust's own tags, which pass ``probe_args``
    (:data:`_PROBE_ARGS`, #2958).
    """
    from django.http import HttpRequest
    from django.template import Context
    from django.template.base import Token, TokenType

    # The end tag the bridge will hunt for: a `simple_block_tag`'s `end_name`,
    # or — for a raw tag that names its closing tag itself, as djust's own
    # `end_theme_card_block` does — the `end_name` its closure carries (#2894).
    end_name = _end_name(compile_func, name)
    calls: List[Tuple[str, ...]] = []
    parser = _parser([Token(TokenType.TEXT, _PROBE_BODY), Token(TokenType.BLOCK, end_name)])
    original_parse = parser.parse

    def counting_parse(parse_until: Any = None) -> Any:
        calls.append(tuple(parse_until or ()))
        return original_parse(parse_until)

    parser.parse = counting_parse  # type: ignore[method-assign]
    try:
        node = compile_func(parser, _token(name, list(probe_args or [])))
    except Exception as exc:  # noqa: BLE001 — the reason is reported, never raised here
        if not calls:
            return "it could not be compiled for probing without arguments (%s: %s)" % (
                type(exc).__name__,
                exc,
            )
        return _segments_reason(calls, end_name)
    if not calls:
        return "it reads the token stream directly (next_token / skip_past)"
    if len(calls) != 1 or calls[0] != (end_name,):
        return _segments_reason(calls, end_name)
    ctx = Context(_ProbeLenientDict(), autoescape=True)
    visible = {key for layer in ctx.dicts for key in layer}
    sentinel = _plant_sentinel(node, visible)
    if sentinel is None:
        return "its node does not keep the parsed body as a nodelist"
    request = HttpRequest()
    request.path = request.path_info = "/"
    ctx.request = request  # type: ignore[attr-defined]
    string_if_invalid, debug = _render_engine_options()
    ctx.template = _stub_template_with(string_if_invalid, debug)
    try:
        node.render(ctx)
    except Exception as exc:  # noqa: BLE001
        return "its node raised while rendering a probe body (%s: %s)" % (type(exc).__name__, exc)
    if not sentinel.rendered:
        return "its node does not render its body (it inspects the nodelist or renders it conditionally)"
    if sentinel.autoescape is not True:
        return "it renders its body with autoescape changed, which the bridge cannot honour"
    if sentinel.pushed:
        return (
            "it renders its body in a modified context (pushes %s), which the bridge cannot honour"
            % (", ".join(sorted(str(k) for k in sentinel.pushed)[:3]))
        )
    return None


def _end_name(compile_func: Callable[..., Any], name: str) -> str:
    """``simple_block_tag``'s end tag: the ``end_name`` its closure carries."""
    try:
        value = inspect.getclosurevars(compile_func).nonlocals.get("end_name")
    except (TypeError, ValueError):
        value = None
    return str(value) if value else f"end{name}"


def _stamp(exc: BaseException) -> None:
    try:
        setattr(exc, _RAISED_BY_LIBRARY, True)
    except Exception:  # noqa: BLE001 — an exception type with __slots__; nothing to do
        logger.debug("Could not stamp %r as library-raised", exc)


# ---------------------------------------------------------------------------
# The generic handlers
# ---------------------------------------------------------------------------


def _builtin_libraries() -> List[Any]:
    global _default_builtins
    if _default_builtins is None:
        from django.template.engine import Engine
        from django.template.library import import_library

        _default_builtins = [import_library(path) for path in Engine.default_builtins]
    return _default_builtins


def _parser(tokens: List[Any]) -> Any:
    """A Django ``Parser`` over ``tokens`` that knows the builtins (so
    ``40|add:2`` inside an operand compiles) and every library loaded so
    far (so a cross-library filter inside an operand resolves)."""
    from django.template.base import UNKNOWN_SOURCE, Origin, Parser

    # The origin Django gives a template built from a string. Every node the
    # parser builds carries it, and `IncludeNode.render` reads
    # `self.origin.template_name`: without one, a raw body holding an
    # `{% include %}` (`{% tabs %}`…`{% tab %}{% include "x.html" %}`) raised
    # AttributeError. The enclosing template's name does not cross the Rust
    # boundary, so a RELATIVE include (`"./x.html"`) gets Django's own
    # "unknown template origin" error, exactly as `Template("…")` does.
    parser = Parser(
        tokens,
        libraries=dict(_engine_state("_loaded", _loaded)),
        builtins=_builtin_libraries(),
        origin=Origin(UNKNOWN_SOURCE),
    )
    for library in _engine_state("_loaded", _loaded).values():
        parser.add_library(library)
    return parser


def _token(name: str, args: List[str]) -> Any:
    from django.template.base import Token, TokenType

    return Token(TokenType.BLOCK, " ".join([name, *args]))


class _StubEngine:
    """What a Django node reads off ``context.template.engine``.

    ``string_if_invalid`` / ``debug`` for ``FilterExpression.resolve`` and
    ``Variable._resolve_lookup``; ``get_template`` / ``select_template`` for
    ``InclusionNode.render``. A template object handed in by the tag
    (``@register.inclusion_tag(engine.get_template("x.html"))``) is returned
    as it is; a name goes to the backend of the enclosing render, else to
    the project's djust backend, else to Django's loader.
    """

    string_if_invalid = ""
    debug = False
    autoescape = True

    def get_template(self, name: Any) -> Any:
        if hasattr(name, "render"):
            return _engine_level(name)
        return _engine_level(_template_backend().get_template(name))

    def select_template(self, names: Any) -> Any:
        return _engine_level(_template_backend().select_template(names))


def _engine_level(template: Any) -> Any:
    """A template ``InclusionNode.render`` can call with a ``Context`` (#3024).

    Django's node renders what ``context.template.engine`` hands back with
    ``t.render(context.new(...))`` — an ENGINE-level
    ``django.template.base.Template`` takes that ``Context``. The BACKEND
    wrapper Django's loader and the ``DjangoTemplates`` backend return
    (``django.template.backends.django.Template``) accepts only a dict and
    raised "context must be a dict rather than Context" for every third-party
    inclusion tag in a LiveView template when the project has no djust
    backend. Unwrap it to the engine template it carries, which is what
    Django's own engine would have used. djust's ``DjustTemplate`` already
    accepts a ``Context`` and is returned as it is.
    """
    from django.template.backends.django import Template as DjangoBackendTemplate

    if isinstance(template, DjangoBackendTemplate):
        return template.template
    return template


class _StubTemplate:
    engine = _StubEngine()
    name = "<djust library tag>"
    #: No node's origin: Django then adds no source lines to an error, which it would look for
    #: in a template that does not exist.
    origin = object()


class _LoaderBackend:
    """Django's ``template.loader`` as a backend-shaped object."""

    def get_template(self, name: str) -> Any:
        from django.template import loader

        return loader.get_template(name)

    def select_template(self, names: Any) -> Any:
        from django.template import loader

        return loader.select_template(names)


def _template_backend() -> Any:
    backend = _active_backend()
    if backend is not None:
        return backend
    try:
        from django.template import engines

        # Duck-typed rather than `isinstance(engine, DjustTemplateBackend)`
        # (#2847): that import and this module's own deferred import back
        # from `template/backend.py` formed a cycle in the static import
        # graph — harmless at runtime (both are function-local, so neither
        # module is ever mid-import when the other is loaded), but flagged
        # by CodeQL's `py/cyclic-import`. The marker attribute identifies the
        # same class with no import in either direction.
        for engine in engines.all():
            if getattr(engine, "_is_djust_template_backend", False):
                return engine
    except Exception:  # noqa: BLE001 — no configured engines; fall through
        logger.debug("No djust template backend configured; using Django's loader")
    return _LoaderBackend()


def _materialize_lazy(value: Any) -> Any:
    """``str()`` every lazy ``Promise`` reachable in a binding value (#2558).

    Walks dicts and lists; a ``SafeString`` proxy keeps its marker (``str``
    of a ``SafeString`` is a ``SafeString``). Anything that is not a promise
    crosses untouched.
    """
    # Exact builtin leaves cannot be lazy proxies. Leave subclasses on the
    # general path so custom values and SafeString keep their existing behavior.
    value_type = type(value)
    if (
        value is None
        or value_type is str
        or value_type is int
        or value_type is float
        or value_type is bool
    ):
        return value
    if isinstance(value, Promise):
        return str(value)
    if isinstance(value, dict):
        return {k: _materialize_lazy(v) for k, v in mapping_items(value)}
    if isinstance(value, (list, tuple)):
        materialized = [_materialize_lazy(v) for v in value]
        if isinstance(value, tuple):
            if isinstance(getattr(type(value), "_fields", None), tuple):
                return type(value)(*materialized)
            return type(value)(materialized)
        return materialized
    return value


def _render_node(
    node: Any,
    context: Dict[str, Any],
    autoescape: bool = True,
    shares_render_context: bool = False,
) -> Tuple[Any, Dict[str, Any]]:
    """``node.render`` on a Django ``Context`` over ``context``; the output
    ``mark_safe``'d (see the module docstring) and the context writes the
    node made, as the diff of ``ctx.dicts[-1]``.

    ``autoescape`` is the renderer's current ``{% autoescape %}`` policy
    (#2556), handed to the Django ``Context`` so Django's own node applies
    it: ``SimpleNode.render`` skips its ``conditional_escape`` under ``off``
    and an ``InclusionNode``'s ``context.new()`` copies the flag."""
    from django.template import Context
    from django.utils.safestring import mark_safe

    from djust._internal.render.include_guard import include_guard_scope
    from .template_bridge_floor import floor_scope

    before = dict(context)
    # `dict(context)`, NOT `context` — identical to the raw-block handler's
    # `render` below, which is the same construction on a parallel path
    # (#1646). `Context(d)` keeps `d` as `dicts[-1]`, so passing the CALLER's
    # dict lets a node's `context[var] =` write through to it; the copy keeps
    # the node's writes inside the returned `bindings` diff, where they belong.
    use_l10n, use_tz = _current_format_flags.get()
    ctx = Context(dict(context), autoescape=autoescape, use_l10n=use_l10n, use_tz=use_tz)
    if "request" in context:
        ctx.request = context["request"]
    ctx.template = _stub_template_with(*_render_engine_options())
    _share_render_context(ctx, shares_render_context)
    # #3771: every `Variable` the node resolves against `ctx` is walked through the serialization
    # floor, as `{{ }}` is; see `template_bridge_floor`.
    # #3880: a node Django renders may render a TEMPLATE (an inclusion tag's) through Django's
    # engine; its `{% include obj %}` is held to the template-call guard like every other one.
    with include_guard_scope():
        with floor_scope(ctx):
            output = node.render(ctx)
    after = ctx.dicts[-1]
    bindings = {
        key: value for key, value in after.items() if key not in before or before[key] is not value
    }
    # A `gettext_lazy` proxy must cross the boundary as the STRING it
    # renders as (#2558): `get_language_info` binds a dict whose
    # `name_translated` is a lazy proxy, and the Rust `Value` extraction
    # mangled the un-materialized proxy into a list of characters. Only
    # lazy PROMISES are materialized — a list, a dict or a model instance a
    # sibling might consume as an object must cross as itself.
    bindings = {key: _materialize_lazy(value) for key, value in bindings.items()}
    if output is None:
        output = ""
    return mark_safe(str(output)), bindings


class LibraryTagHandler:
    """The generic inline handler: a ``simple_tag``, an ``inclusion_tag``, or
    a raw ``@register.tag`` that builds its node from its own token."""

    #: Whether the handler always emits its body, so its ``dj-model`` bindings count
    #: (``block_tag_handler_emits_body``). Built-in tags set it; see ``rust_handlers.EMITS_BODY_TAGS``.
    EMITS_BODY: bool = False

    #: Share the render's ``RenderContext`` (#3044). True only for djust's own
    #: tags in :data:`_DJUST_TAGS_BRIDGED`; see :data:`_render_scope`.
    shares_render_context = False

    RESOLVE_ARG_POSITIONS: frozenset = frozenset()
    RETURNS_BINDINGS = True

    #: Hand ``render`` the surrounding ``{% autoescape %}`` policy as the
    #: ``autoescape=`` keyword (#2556). The bridge is the one handler kind
    #: that needs it: the node renders on a Django ``Context``, and the
    #: ``mark_safe``'d return makes the registry's own ``escape_handler_return``
    #: a no-op, so ``Context(autoescape=…)`` is the only place the policy can
    #: land. An opt-in flag rather than a term of ``RETURNS_BINDINGS``, which
    #: is public: passing the kwarg unconditionally is a ``TypeError`` for
    #: every handler that does not name the parameter (``{% url %}``, #2563).
    WANTS_AUTOESCAPE = True

    def __init__(self, label: str, name: str, compile_func: Callable[..., Any]) -> None:
        self.label = label
        self.name = name
        self.compile_func = compile_func
        # Compiled once per distinct argument list, like Django compiles a
        # tag once per template. A stateful node therefore keeps its state
        # per process rather than per template — documented divergence.
        self._nodes: Dict[Tuple[str, ...], Any] = {}
        # A `simple_tag` / `inclusion_tag` that is NOT handed the context can
        # bind only Django's `as <name>` target, so a use without `as` leaves
        # later siblings' partial-render fragments reusable (#4124). A raw
        # `@register.tag` node, or any tag given the context, may write any
        # name and keeps the conservative default.
        self.BINDS_ONLY_AS_VAR = _binds_only_as_var(compile_func)

    def _compile(self, args: List[str]) -> Any:
        key = tuple(args)
        node = self._nodes.get(key)
        if node is None:
            node = self.compile_func(_parser([]), _token(self.name, args))
            self._nodes[key] = node
        return node

    def validate_at_parse(self, args: List[str]) -> None:
        """Compile the tag without executing its render-time application code."""
        try:
            self._compile(args)
        except BaseException as exc:
            _stamp(exc)
            raise

    def render(
        self, args: List[str], context: Dict[str, Any], autoescape: bool = True
    ) -> Tuple[Any, Dict[str, Any]]:
        try:
            return _render_node(
                self._compile(args), context, autoescape, self.shares_render_context
            )
        except BaseException as exc:
            _stamp(exc)
            raise


class RefusedTagHandler:
    """A raw ``@register.tag`` that consumes a body — registered so the parser
    refuses it LOUDLY, per tag, the moment a template uses it (#2547).

    The Rust parser reads ``REFUSE_AT_PARSE`` at registration and raises
    Django's ``TemplateSyntaxError`` with this message instead of building a
    node; ``render`` is never reached (it exists only because the registry
    requires one).
    """

    RETURNS_BINDINGS = True
    WANTS_AUTOESCAPE = True

    def __init__(self, label: str, name: str, reason: str = "") -> None:
        self.label = label
        self.name = name
        self.reason = reason
        self.REFUSE_AT_PARSE = (
            "'%s' from library '%s' is a raw @register.tag that consumes a block "
            "and cannot be bridged: %s. A wrapper — one parser.parse(('end<name>',)) "
            "whose node renders its body as-is — is bridged automatically (ADR-030); "
            "give this tag a native handler (djust.register_block_tag_handler) or, on "
            "Django 5.2+, port it to @register.simple_block_tag."
            % (name, label, reason or "its shape is not a plain wrapper")
        )

    def render(
        self, args: List[str], context: Dict[str, Any], autoescape: bool = True
    ) -> Tuple[Any, Dict[str, Any]]:
        from django.template import TemplateSyntaxError

        exc = TemplateSyntaxError(self.REFUSE_AT_PARSE)
        _stamp(exc)
        raise exc


class LibraryBlockTagHandler(LibraryTagHandler):
    """The generic block handler: a ``simple_block_tag``.

    The Rust engine has already rendered the body (it arrives as a
    ``SafeString``, #2379). Django's compile function is handed a parser
    whose token stream is exactly ``[TEXT(body), BLOCK(end_name)]``, so its
    own ``parser.parse((end_name,))`` + ``delete_first_token()`` consume the
    rendered body as one ``TextNode`` — ``nodelist.render`` then yields the
    body, marked safe, as ``content``.
    """

    def __init__(self, label: str, name: str, compile_func: Callable[..., Any]) -> None:
        super().__init__(label, name, compile_func)
        self.end_name = _end_name(compile_func, name)

    def validate_at_parse(self, args: List[str]) -> None:
        # Let Django validate the signature, but stop exactly where it asks
        # for the body. Argument errors must not hide errors inside that body.
        class BodyReached(Exception):
            pass

        def stop_at_body(*args: Any, **kwargs: Any) -> Any:
            raise BodyReached

        parser = _parser([])
        parser.parse = stop_at_body  # type: ignore[method-assign]
        try:
            self.compile_func(parser, _token(self.name, args))
        except BodyReached:
            pass
        except BaseException as exc:
            _stamp(exc)
            raise

    def validate_after_body(self, args: List[str]) -> None:
        from django.template.base import Token, TokenType

        try:
            tokens = [Token(TokenType.BLOCK, self.end_name)]
            self.compile_func(_parser(tokens), _token(self.name, args))
        except BaseException as exc:
            _stamp(exc)
            raise

    def render(  # type: ignore[override]
        self, args: List[str], content: Any, context: Dict[str, Any], autoescape: bool = True
    ) -> Tuple[Any, Dict[str, Any]]:
        from django.template.base import Token, TokenType

        try:
            tokens = [Token(TokenType.TEXT, content), Token(TokenType.BLOCK, self.end_name)]
            node = self.compile_func(_parser(tokens), _token(self.name, args))
            return _render_node(node, context, autoescape, self.shares_render_context)
        except BaseException as exc:
            _stamp(exc)
            raise


def _render_engine_options() -> Tuple[str, bool]:
    backend = _active_backend()
    return (
        str(getattr(backend, "string_if_invalid", "") or ""),
        bool(getattr(backend, "debug", False)),
    )


def _stub_template_with(string_if_invalid: str, debug: bool) -> Any:
    """Carry the active backend's variable-resolution and debug settings."""
    engine = _StubEngine()
    engine.string_if_invalid = string_if_invalid
    engine.debug = debug
    template = _StubTemplate()
    template.engine = engine
    return template


class _CachedProvenanceFragment(str):
    """Fragment bytes and literal-only context stored atomically under Django's usual key.

    A backend that strips subclass metadata returns an ordinary string, which
    is uncertain on a tracked hit. Django can still consume the string itself.
    """

    literal_only: Optional[str] = None
    blank_only: Optional[str] = None
    literal_blocked: bool = False


class CacheTagHandler:
    """``{% cache expiry fragment [vary…] [using="alias"] %}…{% endcache %}``.

    A LAZY-BODY handler (#2658): it is called as ``before_body(args, context)``
    BEFORE the body exists and answers a cache HIT with the stored fragment, so
    the render the tag is there to avoid is genuinely not paid for. Only a MISS
    reaches ``after_body``, which stores what the body produced. The ordinary
    block contract hands ``render()`` a body that has ALREADY been rendered,
    which made this tag correct and pointless: the output on a hit was the
    cached one either way, and the work had been done regardless. See
    ``read_lazy_body`` in ``crates/djust_templates/src/registry.rs`` for the
    protocol.

    That is Django's own order — ``CacheNode.render`` resolves its operands,
    computes the key and consults the cache, and only then touches
    ``self.nodelist`` — and it carries Django's consequences: a body with side
    effects (a ``{% cycle %}``, an ``as``-binding, a lazily-evaluated queryset)
    no longer runs on a hit, because in Django it never did.

    Argument handling is Django's, token for token (``defaulttags`` has no say
    here; this is ``django/templatetags/cache.py``):

    * ``args[0]`` — the expiry (Django's ``tokens[1]``; ``args`` excludes the
      tag name) — is a FilterExpression, so it may be a
      variable, and ``None`` means "cache forever".
    * ``args[1]`` — the fragment name (Django's ``tokens[2]``) — is used RAW. Django's own comment is
      "fragment_name can't be a variable", so it is not resolved here either.
    * the rest vary the key, and each IS resolved.
    * ``using="alias"`` selects the cache; an unknown alias is a
      ``TemplateSyntaxError``, not a fallback.

    EVERY resolved operand goes through :func:`_resolve_cache_operand`, which
    is `FilterExpression.resolve(context)` against a ``Context`` bound to the
    active backend's engine — the same call ``CacheNode.render`` makes, with
    no ``ignore_failures``. An earlier version had its own miss policy (a
    sentinel mapped to ``None`` for the vary operands and to an
    "unknown variable" error for the expiry), and its comment said Django
    resolves the vary operands with ``ignore_failures``. Django's source says
    otherwise — `vary_on = [var.resolve(context) for var in self.vary_on]` —
    and the divergence was not cosmetic: an unresolvable vary operand became
    ``None`` here and ``string_if_invalid`` (``''``) in Django, so the two
    engines hashed DIFFERENT `make_template_fragment_key` keys for the same
    fragment (#2658).
    """

    #: Two-phase: this handler decides whether the body renders at all (#2658).
    LAZY_BODY: bool = True

    #: Raw tokens: this handler resolves what Django resolves and leaves the
    #: fragment name alone, which no positional policy can express.
    RESOLVE_ARG_POSITIONS: frozenset = frozenset()

    def validate_at_parse(self, args: List[str]) -> None:
        from django.template.base import Token, TokenType
        from django.templatetags.cache import do_cache

        try:
            do_cache(_parser([Token(TokenType.BLOCK, "endcache")]), _token("cache", args))
        except BaseException as exc:
            _stamp(exc)
            raise

    def before_body(self, args: List[str], context: Dict[str, Any]) -> Tuple[Optional[str], Any]:
        """Phase one: the key, and the stored fragment if there is one.

        Returns ``(output, state)``. ``output`` is the cached fragment on a
        HIT — and the body is then never rendered — or ``None`` to ask for it.
        ``state`` is the ``(backend, key, expire_time)`` :meth:`after_body`
        stores under, carried across the body render so phase two does not
        resolve every operand a second time.
        """
        from django.utils.safestring import mark_safe

        backend, key, expire_time = self._plan(args, context)
        cached = backend.get(key)
        if cached is None:
            return None, (backend, key, expire_time)
        # A stored fragment is rendered markup — the same thing the miss path
        # returns, which the bridge hands over already ``mark_safe``'d — so it
        # is inserted raw rather than escaped a second time. Locmem happens to
        # round-trip the ``SafeString`` through pickle; Redis and memcached do
        # not, and the tag must not emit ``&lt;b&gt;`` on the backends that
        # store bytes.
        # Metadata belongs to this exact cached object. A separate side key
        # could survive an external overwrite with identical bytes but different
        # provenance. Old/plain entries or serializers dropping metadata are
        # uncertain: their literal/value boundaries cannot be recovered from text.
        context["_djust_cached_literal_blocked"] = (
            getattr(cached, "literal_blocked", False)
            if isinstance(cached, _CachedProvenanceFragment)
            else False
        )
        context["_djust_cached_literal_only"] = (
            getattr(cached, "literal_only", None)
            if isinstance(cached, _CachedProvenanceFragment)
            else None
        )
        context["_djust_cached_blank_only"] = (
            getattr(cached, "blank_only", None)
            if isinstance(cached, _CachedProvenanceFragment)
            else None
        )
        return mark_safe(cached), (backend, key, expire_time)

    def after_body(self, args: List[str], content: str, context: Dict[str, Any], state: Any) -> str:
        """Phase two, reached on a MISS only: store what the body rendered.

        The stored bytes are the body's, unchanged — the same fragment the
        single-phase version stored.
        """
        backend, key, expire_time = state
        fragment = content
        if "_djust_body_literal_only" in context:
            fragment = _CachedProvenanceFragment(content)
            fragment.literal_only = context["_djust_body_literal_only"]
            fragment.blank_only = context.get("_djust_body_blank_only")
            fragment.literal_blocked = context.get("_djust_body_literal_blocked", False)
        backend.set(key, fragment, expire_time)
        return content

    def _plan(self, args: List[str], context: Dict[str, Any]) -> Tuple[Any, str, Any]:
        """The backend, the fragment key and the expiry, as Django computes them."""
        from django.core.cache import InvalidCacheBackendError, caches
        from django.core.cache.utils import make_template_fragment_key
        from django.template import TemplateSyntaxError

        tokens = list(args)
        if len(tokens) < 2:
            raise TemplateSyntaxError("'cache' tag requires at least 2 arguments.")

        cache_name = None
        # Django's guard is `len(tokens) > 2`, NOT "is there a last token":
        # `{% cache 10 using="default" %}` has only two operands, so the
        # trailing token is the FRAGMENT NAME (literally `using="default"`),
        # not a cache selector. Popping it there left one operand and raised
        # `IndexError` — an unhandled crash on input Django renders.
        if len(tokens) > 2 and tokens[-1].startswith("using="):
            cache_name = _resolve_cache_operand(tokens.pop()[len("using=") :], context)

        expire_token, fragment_name, vary_tokens = tokens[0], tokens[1], tokens[2:]

        if cache_name is not None:
            try:
                cache_backend = caches[cache_name]
            except InvalidCacheBackendError as exc:
                # `%r`, as Django writes it — the bare name read as though a
                # cache called `nosuch` might exist under another spelling.
                raise TemplateSyntaxError(
                    f"Invalid cache name specified for cache tag: {cache_name!r}"
                ) from exc
        else:
            # Django's `CacheNode.render`: a cache named `template_fragments`
            # is preferred over `default` when one exists.
            try:
                cache_backend = caches["template_fragments"]
            except InvalidCacheBackendError:
                cache_backend = caches["default"]

        # Unresolvable is NOT its own error case. `FilterExpression.resolve`
        # substitutes `string_if_invalid` (`''` by default) and the `int()`
        # below then refuses it, which is how Django reports
        # `{% cache nope "f" %}` — as a non-integer timeout of `''`, never as
        # an unknown variable. (`CacheNode.render` does carry an
        # unknown-variable branch, but `FilterExpression` never propagates
        # `VariableDoesNotExist` to it, so it is unreachable there too.) The
        # literal `None` is a different thing and does mean forever.
        expire_time = _resolve_cache_operand(expire_token, context)
        if expire_time is not None:
            try:
                expire_time = int(expire_time)
            except (ValueError, TypeError) as exc:
                # Django double-quotes the tag name in BOTH timeout messages
                # while single-quoting it in the arity ones. Verbatim (#2581).
                raise TemplateSyntaxError(
                    f'"cache" tag got a non-integer timeout value: {expire_time!r}'
                ) from exc

        # Django: `vary_on = [var.resolve(context) for var in self.vary_on]` —
        # the same resolution as everything else, NOT `ignore_failures`.
        vary_on = [_resolve_cache_operand(token, context) for token in vary_tokens]
        return cache_backend, make_template_fragment_key(fragment_name, vary_on), expire_time


def _resolve_cache_operand(token: str, context: Dict[str, Any]) -> Any:
    """One ``{% cache %}`` operand, resolved exactly as ``CacheNode`` resolves it.

    Django's own ``FilterExpression`` — through the same synthetic parser the
    rest of this module uses, so a literal, a dotted lookup and a FILTER chain
    (``{% cache 2|noop:"x y" k %}``) all behave as Django behaves, with its
    libraries in scope — resolved against a ``Context`` BOUND to the active
    backend's engine.

    The binding is what makes this Django's semantics rather than an
    approximation: `FilterExpression.resolve` reads `string_if_invalid` off
    `context.template.engine` when a lookup fails, and reaching for it on an
    unbound `Context` is an `AttributeError` — which is why the version this
    replaces passed `ignore_failures=True` and then had to invent a miss policy
    of its own. That policy disagreed with Django twice (#2658): it turned an
    unresolvable vary operand into `None` rather than `''`, changing the
    `make_template_fragment_key` HASH, and it reported an unresolvable expiry
    as an unknown variable rather than as a non-integer timeout.
    """
    from django.template import Context as DjangoContext

    from .template_bridge_floor import floor_scope

    ctx = DjangoContext(dict(context))
    ctx.template = _stub_template_with(*_render_engine_options())
    # #3771: a vary-on / expiry operand is a template author's path like any other.
    with floor_scope(ctx):
        return _parser([]).compile_filter(token.strip()).resolve(ctx)


def _bridge_bespoke_block_tag(label: str, name: str) -> bool:
    """Register one of :data:`_BESPOKE_BLOCK_TAGS` (#2517).

    Same collision policy as every other bridge path: a name djust itself owns
    is never displaced.
    """
    if not _may_override(name):
        _warn_refused(label, name)
        return False
    from djust._rust import register_block_tag_handler, unregister_tag_handler

    handler = CacheTagHandler()
    register_block_tag_handler(name, _BESPOKE_BLOCK_TAGS[name], handler)
    unregister_tag_handler(name)
    _engine_state("_owned_tags", _owned_tags)[name] = (label, handler)
    return True


class LibraryRawBlockTagHandler:
    """The raw-body block handler (#2558): the body is Django's to parse.

    The Rust parser hands over the body as UN-rendered template source (the
    msgid data ``blocktranslate`` builds its catalog key from). This handler
    re-lexes it with Django's OWN ``Lexer``, appends the end token Django's
    compile function breaks on, and calls the library's OWN compile function
    on a synthetic ``Parser`` — so ``with`` / ``count`` / ``plural`` /
    ``context`` / ``trimmed`` / ``asvar``, both legacy spellings, and all
    seven syntax errors are Django's code with Django's text, byte for byte.
    Compiled once per ``(args, body)`` like Django compiles once per
    template; ``BlockTranslateNode`` is stateless so the cache is sound.

    ``count`` with a non-number raises Django's render-time
    ``TemplateSyntaxError`` from inside the node; it crosses WHOLE through
    the ``RETURNS_BINDINGS`` exception channel (#2547) — parity is the
    point, a LiveView page 500s exactly as Django's does.
    """

    #: Whether the handler always emits its body, so its ``dj-model`` bindings count
    #: (``block_tag_handler_emits_body``). Built-in tags set it; see ``rust_handlers.EMITS_BODY_TAGS``.
    EMITS_BODY: bool = False

    #: Share the render's ``RenderContext`` (#3044). True only for djust's own
    #: tags in :data:`_DJUST_TAGS_BRIDGED`; see :data:`_render_scope`.
    shares_render_context = False

    RETURNS_BINDINGS = True

    def __init__(
        self,
        label: str,
        name: str,
        compile_func: Callable[..., Any],
        libraries: Tuple[Any, ...] = (),
    ) -> None:
        self.label = label
        self.name = name
        self.compile_func = compile_func
        self.end_name = "end" + name
        # Libraries the BODY needs whether or not the template loaded them:
        # a tag whose body holds its own child tags (`{% tabs %}` / `{% tab %}`)
        # is registered with the Rust engine process-wide, without a load.
        self.libraries = libraries
        self._nodes: Dict[Tuple[Tuple[str, ...], str], Any] = {}

    def _compile(self, args: List[str], body: str) -> Any:
        from django.template.base import Lexer, Token, TokenType

        key = (tuple(args), body)
        node = self._nodes.get(key)
        if node is None:
            tokens = Lexer(body).tokenize()
            tokens.append(Token(TokenType.BLOCK, self.end_name))
            parser = _parser(tokens)
            for library in self.libraries:
                parser.add_library(library)
            node = self.compile_func(parser, _token(self.name, args))
            self._nodes[key] = node
        return node

    def _string_if_invalid(self) -> Tuple[str, bool]:
        return _render_engine_options()

    #: The same opt-in the inline bridge declares (#2556). `{% blocktranslate %}`
    #: resolves its `%(var)s` placeholders INSIDE `BlockTranslateNode`, against
    #: this `Context`, so `Context(autoescape=…)` is the only place the
    #: surrounding policy can land — the `mark_safe`'d return makes the
    #: registry's own escape a no-op. Without it,
    #: `{% autoescape off %}{% blocktranslate %}{{ hostile }}{% endblocktranslate %}`
    #: escaped where Django inserts raw. Unreachable until #2556 implemented
    #: `{% autoescape %}` (the tag was refused before), which is why the two
    #: landed together.
    WANTS_AUTOESCAPE = True

    @contextmanager
    def _recording_dj_model(self) -> Iterator[None]:
        """A handler declaring ``EMITS_BODY`` (it renders exactly the parts of its body it emits)
        reports the template-text ``dj-model`` bindings of its render to the view render recording
        them. Any other raw-block body never counts."""
        if not getattr(self, "EMITS_BODY", False):
            yield
            return
        from djust._rust import dj_model_recording_active, record_dj_model_bindings

        if not dj_model_recording_active():
            yield
            return
        from djust._internal.render.dj_model_bindings import record_bindings

        with record_bindings() as fields:
            yield
        record_dj_model_bindings(sorted(fields))

    def render(  # type: ignore[override]
        self, args: List[str], body: str, context: Dict[str, Any], autoescape: bool = True
    ) -> Tuple[Any, Dict[str, Any]]:
        from django.template import Context
        from django.utils.safestring import mark_safe

        from djust._internal.render.include_guard import include_guard_scope
        from .template_bridge_floor import floor_scope

        try:
            before = dict(context)
            use_l10n, use_tz = _current_format_flags.get()
            ctx = Context(dict(context), autoescape=autoescape, use_l10n=use_l10n, use_tz=use_tz)
            string_if_invalid, debug = self._string_if_invalid()
            ctx.template = _stub_template_with(string_if_invalid, debug)
            if "request" in context:
                ctx.request = context["request"]
            # The same as `_render_node` (#3044, #1646).
            _share_render_context(ctx, self.shares_render_context)
            # `push_state` as `Template.render` does: with debug on, a node that raises in the
            # body is looked up through `render_context.template`.
            with (
                self._recording_dj_model(),
                include_guard_scope(),
                ctx.render_context.push_state(ctx.template, isolated_context=False),
            ):
                with floor_scope(ctx):
                    output = self._compile(list(args), body).render(ctx)
            after = ctx.dicts[-1]
            bindings = {
                key: value
                for key, value in after.items()
                if key not in before or before[key] is not value
            }
            if output is None:
                output = ""
            # Django never re-escapes a node's output (the module docstring):
            # BlockTranslateNode escaped its placeholders INSIDE the node and
            # the `%`-formatted result is final text.
            return mark_safe(str(output)), bindings
        except BaseException as exc:
            _stamp(exc)
            raise


__all__ = [
    "LibraryBlockTagHandler",
    "LibraryRawBlockTagHandler",
    "LibraryTagHandler",
    "RefusedTagHandler",
    "install_loader",
    "install_translator",
    "load_libraries",
    "owned_tags",
    "raised_by_library",
    "register_backend_libraries",
    "reassert",
    "rendering_with_backend",
]
