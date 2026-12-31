"""ADR-032 component-scoped rendering and runtime helper utilities (#4530)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from djust._internal.transport.save_executor import (  # noqa: F401
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    ConnectionRateLimiter,
    ContextManager,
    Dict,
    EVENT_STATE_SAVE_TIMEOUT_S,
    ExplicitSaveDeferred,
    LateSaveDropped,
    List,
    MappingProxyType,
    Optional,
    PROTOCOL_VERSION,
    Protocol,
    RuntimeTurnPort,
    SHUTDOWN_FLUSH_DEADLINE_S,
    ThreadPoolExecutor,
    Tuple,
    Turn,
    Union,
    _DOCUMENT_HEAD_RE,
    _DOCUMENT_TITLE_RE,
    _EXPLICIT_MAX_DEFERRALS,
    _EXPLICIT_SAVE_DEFERRED_MESSAGE,
    _FLUSH_REQUEST_LOCK_WAIT_S,
    _LIVE_FLUSHES,
    _REFUSALS_BEFORE_FORGET,
    _SAVE_NEVER_STARTED,
    _SAVE_POOL_SIZE,
    _SAVE_START_TIMEOUT_S,
    _STATE_FLUSH_LOCK_WAIT_S,
    _STATE_FLUSH_RETRY_S,
    _SaveExecutor,
    _TurnLockBusy,
    _UNSAVED_NOTICE_MESSAGE,
    _UNSAVED_RUNTIMES,
    _WorkReleased,
    _abandon_failed_turn,
    _await_save,
    _call_handler,
    _close_old_connections_quietly,
    _detach_from_finished_request,
    _diagnostics_policy_allows,
    _discard_turn_effects,
    _drop_processor_replay,
    _groups_of_other_views,
    _head_title_inner,
    _in_request_scoped_executor,
    _is_refusal,
    _leave_request_executors,
    _load_and_name_flush_group,
    _log_unobserved_save_failure,
    _mints_no_client_snapshot,
    _mount_tenant_scope,
    _per_turn,
    _queued_title,
    _request_save_executor,
    _run_explicit_save,
    _run_with_connection_hygiene,
    _runtime_diagnostic_scope,
    _safe_error,
    _save_executor,
    _save_executor_lock,
    _save_running_for,
    _save_session_writes,
    _save_session_writes_unless,
    _save_started_at,
    _session_row_gone,
    _shared_render,
    _spawn_save,
    _state_jitter,
    _store_session_writes_sync,
    _tenant_context,
    _title_value,
    _turn_session,
    _unless_released,
    _unmount_on_failure,
    _validate_event_security,
    _view_document_source,
    apply_restored_state,
    asyncio,
    attribute_names,
    call_async_result,
    call_hook,
    collections,
    contextlib,
    contextvars,
    current_turn,
    document_title,
    event_error_ref,
    explicit_state_save_timeout,
    fast_json_loads,
    flush_unsaved_states,
    get_handler_coerce_setting,
    handle_exception,
    hashlib,
    inspect,
    join_listen_channels,
    join_view_push_group,
    leave_consumer_view_groups,
    logger,
    logging,
    maybe_start_tick_task,
    navigation_title,
    navigation_title_variables,
    re,
    rows_written,
    run_handle_params,
    run_turn,
    runtime_checkable,
    sanitize_for_log,
    snapshot_delivers_nothing,
    store_turn_session_writes,
    sync_reports_render_needed,
    sync_to_async,
    sys,
    take_consumer_view_groups,
    template_source,
    threading,
    time,
    unquote,
    urlsplit,
    validate_handler_params,
    validated_call_arguments,
    view_groups_of,
    weakref,
    wraps,
    writes_by,
)

if TYPE_CHECKING:
    pass

# --------------------------------------------------------------------------- #
# ADR-032 — component-scoped rendering (#2917)
# --------------------------------------------------------------------------- #

#: ``LiveComponent._bind`` stores a view's bound component under this
#: prefix + the attribute name (``_component_nav``); that is the key the
#: change-detection snapshot sees when only the component's State changed.
_COMPONENT_SLOT_PREFIX = "_component_"

_TEMPLATE_TOKEN_RE = re.compile(r"{{.*?}}|{%.*?%}|{#.*?#}", re.S)
_UNRESOLVED_TEMPLATE_RE = re.compile(r"{%\s*(include|extends)\b")


async def _release_failed_view(view: Any) -> None:
    """Release a view whose mount failed or was refused after ``mount()`` ran.

    ``mount()`` may already have registered children, waiters, uploads or live
    handles, and a failing ``connected()`` was entered; the view is gone, so
    its ``disconnected()`` hook runs and they go with it. Never raises.
    """
    from djust._internal.transport.child_lifecycle import arelease_root_view, fire_view_disconnected

    try:
        try:
            await fire_view_disconnected(view)
        finally:
            await arelease_root_view(view, navigation=False, reason="mount_failed")
    except Exception as exc:  # noqa: BLE001 — cleanup after a failure already reported
        from djust._internal.exposure.diagnostics import log_failure_for

        log_failure_for(logger, (view,), exc, "releasing a failed mount raised", level="debug")


def _scoped_component_for(view: Any, changed_keys: Optional[Any]) -> Optional[Any]:
    """ADR-032 D1(a)(c): the ONE assign the handler changed is a bound
    component's slot, and that component declares a template.

    Returns the :class:`~djust.components.base.BoundComponent`, or ``None``
    when the event changed nothing, several things, a plain assign, an
    instance component (D7 — no per-view slot), or a component without a
    template (``{{ nav }}`` is then its dict repr, not markup).
    """
    if not changed_keys or len(changed_keys) != 1:
        return None
    key = next(iter(changed_keys))
    if not isinstance(key, str) or not key.startswith(_COMPONENT_SLOT_PREFIX):
        return None
    name = key[len(_COMPONENT_SLOT_PREFIX) :]
    registry = getattr(view, "_components", None)
    component = registry.get(name) if isinstance(registry, dict) else None
    if component is None:
        return None
    from djust.components.base import BoundComponent

    if not isinstance(component, BoundComponent) or component.component_id != name:
        return None
    if getattr(component._descriptor, "_descriptor_storage_key", None) != key:
        return None
    if not (component.template or component.template_name):
        return None
    return component


def _template_is_component_opaque(source: str, name: str) -> bool:
    """ADR-032 D2 on a template SOURCE: every reference to ``name`` is the bare
    ``{{ name }}`` — never ``name.active``, ``name|length``, ``{% for x in
    name %}``, ``{% with name.state as s %}`` — and no ``{% include %}`` /
    ``{% extends %}`` is left that could read it elsewhere. Any other read of
    the component's state would have to re-render too, so such a template
    never takes the scoped path. Conservative by construction: the name
    inside a string literal or a comment tag also says "not opaque".
    """
    word = re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)")
    for match in _TEMPLATE_TOKEN_RE.finditer(source):
        token = match.group(0)
        if not word.search(token):
            continue
        if token.startswith("{{") and token[2:-2].strip() == name:
            continue
        return False
    return _UNRESOLVED_TEMPLATE_RE.search(source) is None


def _context_changed_besides(view: Any, context: Dict[str, Any], name: str) -> Optional[str]:
    """ADR-032 D1, verified rather than predicted (review of #2920 🔴1).

    The template is not the only reader of a component's state: a view
    ``@property``, a ``get_context_data`` override or a dep-less ``@computed``
    can derive a value from ``self.nav.active`` that the template reads under
    another name. Such a value lands in the render CONTEXT, so the context is
    compared, key by key, against what the last render synced — the same
    three-layer rule ``_sync_state_to_rust`` applies (identity, value for
    immutables, structural fingerprint for containers; #2664) — and any key
    other than the component's own that changed, appeared or vanished names
    the reason the scoped path is not exact. Returns that key, or ``None``
    when only the component changed.
    """
    from djust.change_detection import deep_digest, fingerprints_by_content
    from djust.mixins.rust_bridge import _FRAMEWORK_KEYS, _IMMUTABLE_TYPES_FOR_SYNC

    prev_refs = getattr(view, "_prev_context_refs", None)
    prev_immutables = getattr(view, "_prev_context_immutables", None)
    prev_fps = getattr(view, "_prev_context_fingerprints", None)
    if prev_refs is None or prev_immutables is None or prev_fps is None:
        return "<no previous render>"
    # The same keys the sync leaves untracked or never diffs: context-
    # processor values, the request handle (re-assigned per event) and the
    # framework keys (``csrf_token``, the settings-constant date formats …).
    from djust.mixins.context import _request_scoped_keys

    skip = _request_scoped_keys(view)
    skip.update(_FRAMEWORK_KEYS)
    skip.add(name)
    for key, value in context.items():
        if key in skip:
            continue
        if isinstance(value, (dict, list, tuple)) or fingerprints_by_content(value):
            # The sync keeps a digest per key (#3998); compare like with like.
            fp, truncated = deep_digest(value)
            if truncated or key not in prev_fps or prev_fps[key] != fp:
                return str(key)
        elif isinstance(value, _IMMUTABLE_TYPES_FOR_SYNC):
            if key not in prev_immutables or prev_immutables[key] != value:
                return str(key)
        elif prev_refs.get(key) != id(value):
            return str(key)
    for key in prev_refs:
        if key not in context and key not in skip:
            return str(key)
    return None


def _view_is_component_opaque(view: Any, name: str) -> bool:
    """D2, decided once per (view class, template source, component) and
    cached on the class. Also false when a memoised ``@computed`` on the
    class lists the component among its dependencies — its value would
    change with the component's state and the template may read it."""
    cls = type(view)
    cache = cls.__dict__.get("_djust_component_opaque")
    if cache is None:
        cache = {}
        setattr(cls, "_djust_component_opaque", cache)
    # A file template (``template_name``) is resolved through the loader —
    # and the Rust inheritance resolver when it extends — on every
    # ``get_template()``; outside DEBUG the files do not change under a
    # running process, so the verdict is keyed by name and the source is
    # read once per class. In DEBUG (hot reload) the source is re-read and
    # hashed every time, so an edit that adds ``{{ nav.active }}`` is seen.
    from django.conf import settings as _dj_settings

    template_name = getattr(view, "template_name", None)
    inline = getattr(view, "template", None)
    key: Tuple[str, str]
    source: Any = None
    if isinstance(template_name, str) and not isinstance(inline, str) and not _dj_settings.DEBUG:
        key = (f"name:{template_name}", name)
        verdict = cache.get(key)
        if verdict is not None:
            return bool(verdict)
    try:
        source = view.get_template()
    except Exception:  # noqa: BLE001 — no template, no scoped path
        return False
    if not isinstance(source, str):
        return False
    if source is not None and not (
        isinstance(template_name, str) and not isinstance(inline, str) and not _dj_settings.DEBUG
    ):
        key = (
            hashlib.sha1(
                source.encode("utf-8", "surrogatepass"), usedforsecurity=False
            ).hexdigest(),
            name,
        )
    verdict = cache.get(key)
    if verdict is None:
        verdict = _template_is_component_opaque(source, name)
        if verdict:
            for attr in attribute_names(cls):  # dir() races class writes (#3151)
                prop = getattr(cls, attr, None)
                deps = getattr(prop, "_computed_deps", None)
                if deps and name in deps:
                    verdict = False
                    break
        if len(cache) > 256:
            cache.clear()
        cache[key] = verdict
    return verdict


def _reconstruct_explicit_page_shell(view: Any, request: Any) -> None:
    """Rebuild an explicit root's page-shell children on a live mount (E3-6).

    Only views whose page shell comes from ``template_name`` inheritance have
    children outside ``dj-root``. The full render registers them (restoring
    their declared server state through the child adapter); the caller's
    root render then reuses them rather than remounting.
    """
    if not getattr(view, "template_name", None) or getattr(view, "template", None):
        return
    from djust._internal.render.child_rendering import render_view_full_template

    if not _page_shell_may_register_children(view):
        # Nothing in the page can mount a child view, so the full render
        # would register nothing; its HTML is never sent (#4295). Asked before
        # ``get_template()``, which a skipped render need not pay for (#4299).
        return
    # Refreshes ``_full_template`` should the view have changed its template
    # since its Rust view was built; with ``DEBUG`` off it is a kept copy.
    view.get_template()
    if getattr(view, "_full_template", None) is None:
        return
    render_view_full_template(view, request)
    view._cached_context = None


#: Tag libraries whose tags never mount a child view: Django's own, djust's
#: ``live_tags`` (whose only child-mounting tag, ``live_render``, is found by
#: name), and djust's component, flash and theme libraries (#4298), whose tags
#: render only the templates ``_LIBRARY_RENDERED_TEMPLATES`` names. Any other
#: ``{% load %}`` of a library with tags may hold a tag that does, so it keeps
#: the full page-shell render (#4295) unless the project lists it in
#: ``DJUST_CONFIG['childless_tag_libraries']``.
_CHILDLESS_TAG_LIBRARIES = frozenset(
    {
        "static",
        "i18n",
        "l10n",
        "tz",
        "cache",
        "humanize",
        "live_tags",
        "djust_components",
        "djust_flash",
        "theme_tags",
    }
)
#: The templates a library on ``_CHILDLESS_TAG_LIBRARIES`` renders from its tags.
#: A project can override any of them (an app template dir earlier in the search
#: order), so a page that loads the library scans them as it scans an include.
#: ``*`` stands for a theme name: ``theme_tags`` picks the active theme's copy
#: first. ``python/djust/tests/test_mount_template_work_4298_4299.py`` keeps this in step
#: with the libraries' source.
_LIBRARY_RENDERED_TEMPLATES: Dict[str, Tuple[str, ...]] = {
    "djust_components": ("djust_components/toast.html",),
    "theme_tags": (
        "djust_theming/theme_head.html",
        "djust_theming/theme_switcher.html",
        "djust_theming/themes/*/theme_switcher.html",
        "djust_theming/components/theme_panel.html",
        "djust_theming/themes/*/components/theme_panel.html",
        "djust_theming/components/theme_mode_button.html",
        "djust_theming/themes/*/components/theme_mode_button.html",
        "djust_theming/components/preset_selector_dropdown.html",
        "djust_theming/themes/*/components/preset_selector_dropdown.html",
        "djust_theming/components/preset_selector_grid.html",
        "djust_theming/themes/*/components/preset_selector_grid.html",
        "djust_theming/components/preset_selector_list.html",
        "djust_theming/themes/*/components/preset_selector_list.html",
    ),
}
#: The module each djust name on ``_CHILDLESS_TAG_LIBRARIES`` must resolve to: an
#: app's own library of the same name (a later app wins in Django's map) or an
#: ``OPTIONS['libraries']`` entry is not vouched for by the name alone (#4298).
_DJUST_LIBRARY_MODULES: Dict[str, str] = {
    "live_tags": "djust.templatetags.live_tags",
    "djust_components": "djust.components.templatetags.djust_components",
    "djust_flash": "djust.templatetags.djust_flash",
    "theme_tags": "djust.theming.templatetags.theme_tags",
}
#: Tags of a child-free library that render more than the scan can read: the
#: component catalogue's previews render any component template, through
#: other libraries and whole views. A file that uses one keeps the render.
_LIBRARY_UNSCANNED_TAGS: Dict[str, Tuple[str, ...]] = {
    "theme_tags": ("component_preview", "component_thumbnail"),
}
_LOAD_TAG_RE = re.compile(r"\{%\s*load\s+(.*?)\s*%\}", re.DOTALL)
#: ``{% extends X %}`` / ``{% include X %}``: the operand, quoted or not.
_TEMPLATE_REF_RE = re.compile(
    r"\{%\s*(?:extends|include)\s+(\"[^\"]*\"|'[^']*'|[^\s%]+)", re.DOTALL
)
#: More templates than this in one page means the scan gives up (renders).
_SHELL_SCAN_MAX_TEMPLATES = 64


def _project_childless_libraries() -> Tuple[str, ...]:
    """``DJUST_CONFIG['childless_tag_libraries']``: names a project vouches for (#4298)."""
    from djust.config import config as djust_config

    names = djust_config.get("childless_tag_libraries") or ()
    if isinstance(names, str):
        names = (names,)
    return tuple(sorted(str(name) for name in names))


def _page_shell_may_register_children(view: Any) -> bool:
    """Whether a full render of ``view``'s page could mount a child view (#4295).

    Reads the raw text of every template the page is built from: the
    ``template_name`` file, each ``{% extends %}`` parent and each
    ``{% include %}`` partial, followed recursively, plus the templates a loaded
    djust library renders (``_LIBRARY_RENDERED_TEMPLATES``). ``False`` only when
    no file names ``live_render``, every ``extends`` / ``include`` operand is a
    quoted template name that resolves, and every ``{% load %}`` is child-free
    (``_library_is_childless``). A tag no template has to load (an engine's
    ``builtins``, a djust tag handler registered outside djust) could mount a
    child unseen, so either keeps the full render. Anything else the scan
    cannot read answers ``True``: the full render runs, as before.
    """
    from djust._internal.render.render_caches import render_caches_enabled
    from djust.mixins.jit import _remember_shell_children, _shell_children_cache
    from djust.utils import get_template_dirs

    from djust.mixins.template import TemplateMixin

    name = getattr(view, "template_name", None)
    if type(name) is not str or not name:
        return True
    if getattr(
        type(view), "get_template", None
    ) is not TemplateMixin.get_template or "get_template" in getattr(view, "__dict__", {}):
        return True  # the page may not be built from these files
    try:
        if _unloaded_tags_may_mount_children():
            return True
        vouched = _project_childless_libraries()
        key = (name, tuple(get_template_dirs()), vouched) if render_caches_enabled() else None
        if key is not None:
            cached = _shell_children_cache.get(key)
            if cached is not None:
                return cached
        answer = _templates_may_register_children(name, vouched)
    except Exception:  # noqa: BLE001 — undecidable: keep the full render
        logger.debug("Page-shell child scan could not read the templates")
        return True
    if key is not None:
        _remember_shell_children(key, answer)
    return answer


def _unloaded_tags_may_mount_children() -> bool:
    """Whether a tag reachable without ``{% load %}`` may come from outside djust."""
    from django.conf import settings

    from djust.template_tags import get_registered_handlers

    for config in getattr(settings, "TEMPLATES", ()) or ():
        if (config.get("OPTIONS") or {}).get("builtins"):
            return True
    for handler in get_registered_handlers().values():
        module = getattr(handler if isinstance(handler, type) else type(handler), "__module__", "")
        if not str(module).startswith("djust."):
            return True
    return False


def _templates_may_register_children(name: str, vouched: Tuple[str, ...] = ()) -> bool:
    """``_page_shell_may_register_children`` for the page whose root file is ``name``."""
    pending = [name]
    seen: set = set()
    libraries_seen: set = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if len(seen) > _SHELL_SCAN_MAX_TEMPLATES:
            return True
        source = _template_file_source(current)
        if source is None:
            return True
        loaded = _source_childless_loads(source, vouched)
        if loaded is None:
            return True
        for library in loaded - libraries_seen:
            libraries_seen.add(library)
            pending.extend(_library_rendered_templates(library))
        for match in _TEMPLATE_REF_RE.finditer(source):
            operand = match.group(1)
            if len(operand) < 3 or operand[0] not in "\"'" or operand[-1] != operand[0]:
                return True  # a variable template name: unknowable here
            # A Django 6 named partial (``"page.html#card"``) lives in its file.
            pending.append(operand[1:-1].partition("#")[0])
    return False


def _library_rendered_templates(library: str) -> List[str]:
    """The templates ``library``'s tags may render, as the scan should read them.

    A plain name is read like an include (it must resolve). A ``*`` pattern is a
    theme's own copy, read wherever a template directory has one.
    """
    import glob
    import os

    from djust.utils import get_template_dirs

    names: List[str] = []
    for entry in _LIBRARY_RENDERED_TEMPLATES.get(library, ()):
        if "*" not in entry:
            names.append(entry)
            continue
        for template_dir in get_template_dirs():
            for path in sorted(glob.glob(os.path.join(glob.escape(template_dir), entry))):
                names.append(os.path.relpath(path, template_dir).replace(os.sep, "/"))
    return names


def _template_file_source(name: str) -> Optional[str]:
    """The raw text of template ``name``, as the template engine would find it."""
    import os

    from djust.utils import get_template_dirs

    for template_dir in get_template_dirs():
        path = os.path.join(template_dir, name)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()
    from django.template import TemplateDoesNotExist, engines

    for backend in engines.all():
        engine = getattr(backend, "engine", None)
        if engine is None:
            continue
        try:
            template, _origin = engine.find_template(name)
        except TemplateDoesNotExist:
            continue
        source = getattr(template, "source", None)
        if isinstance(source, str):
            return source
    return None


def _source_childless_loads(content: Any, vouched: Tuple[str, ...] = ()) -> Optional[set]:
    """The libraries one template file loads, or ``None`` when it could mount a child.

    ``None`` when the text names ``live_render`` or loads a library that
    ``_library_is_childless`` cannot clear.
    """
    if not isinstance(content, str) or "live_render" in content:
        return None
    loaded: set = set()
    for match in _LOAD_TAG_RE.finditer(content):
        words = match.group(1).split()
        # ``{% load name1 name2 %}`` or ``{% load tag1 tag2 from library %}``
        # (Django's own test: three words or more, ``from`` the penultimate).
        if len(words) >= 3 and words[-2] == "from":
            libraries, items = words[-1:], tuple(words[:-2])
        else:
            libraries, items = words, None
        for library in libraries:
            if not _library_is_childless(library, items, vouched):
                return None
            for tag in _LIBRARY_UNSCANNED_TAGS.get(library, ()):
                if (items is None or tag in items) and re.search(
                    r"\{%-?\s*" + tag + r"\b", content
                ):
                    return None
            loaded.add(library)
    return loaded


def _source_may_register_children(content: Any, vouched: Tuple[str, ...] = ()) -> bool:
    """Whether one template file's own text could mount a child view."""
    return _source_childless_loads(content, vouched) is None


def _library_is_childless(
    library: str, items: Optional[Tuple[str, ...]], vouched: Tuple[str, ...] = ()
) -> bool:
    """Whether loading ``library`` (or only ``items`` of it) can mount no child view.

    True for ``_CHILDLESS_TAG_LIBRARIES``, for a library the project vouches for
    (the ``childless_tag_libraries`` setting, or ``register.djust_childless = True``
    in the library itself), and for one whose loaded part registers no tag: a filter cannot mount a
    child view (#4298). A library that cannot be found keeps the full render.
    """
    if library in vouched or (
        library in _CHILDLESS_TAG_LIBRARIES and library not in _DJUST_LIBRARY_MODULES
    ):
        return True
    try:
        from djust.template_libraries import _find_library

        found = _find_library(library)
        if getattr(found, "djust_childless", False) is True:
            return True
        module = _DJUST_LIBRARY_MODULES.get(library)
        if module is not None:
            from importlib import import_module

            if found is getattr(import_module(module), "register", None):
                return True
        tags = getattr(found, "tags", None)
    except Exception:  # noqa: BLE001 — an unknown library: assume it may
        return False
    if not isinstance(tags, dict):
        return False
    if items is None:
        return not tags
    return not any(item in tags for item in items)


def _explicit_descendant(root: Any, view_id: Any) -> Any:
    """Resolve a nested explicit child by ``view_id`` (ADR-038 E3-4).

    Direct children keep their existing lookup. Below them, an explicit root
    routes to a descendant only through the server-owned registry chain, and
    only when exactly one owned explicit descendant carries that id; an
    ambiguous or unknown id is not routed.
    """
    if type(view_id) is not str:
        return None
    matches = []
    pending = [root]
    seen: set = set()
    while pending and len(seen) < 257:
        parent = pending.pop()
        if id(parent) in seen:
            continue
        seen.add(id(parent))
        registry = getattr(parent, "_child_views", None)
        if type(registry) is not dict:
            continue
        for slot, child in tuple(registry.items()):
            if (
                getattr(child, "_parent_view", None) is not parent
                or getattr(child, "_view_id", None) != slot
                or getattr(child, "_djust_child_disposed", False)
            ):
                continue
            if parent is not root and slot == view_id:
                matches.append(child)
            pending.append(child)
    return matches[0] if len(matches) == 1 else None


def _owned_descendants(root: Any) -> List[Any]:
    """Every embedded view the root owns now, through the registry chain (#4179).

    Walks the server-owned registry as :func:`_explicit_descendant` does (a
    child counts only while its parent's registry holds it under its own
    ``view_id`` and it is not disposed), for both exposure policies, bounded
    at 257 views.
    """
    found: List[Any] = []
    pending = [root]
    seen: set = set()
    while pending and len(seen) < 257:
        parent = pending.pop()
        if id(parent) in seen:
            continue
        seen.add(id(parent))
        registry = getattr(parent, "_child_views", None)
        if type(registry) is not dict:
            continue
        for slot, child in tuple(registry.items()):
            if (
                getattr(child, "_parent_view", None) is not parent
                or getattr(child, "_view_id", None) != slot
                or getattr(child, "_djust_child_disposed", False)
                or id(child) in seen
            ):
                continue
            found.append(child)
            pending.append(child)
    return found


def _still_owned(root: Any, child: Any) -> bool:
    """Whether ``child`` is still registered under ``root``, at every level (#4179)."""
    current = child
    for _ in range(16):
        if current is root:
            return True
        if current is None or getattr(current, "_djust_child_disposed", False):
            return False
        parent = getattr(current, "_parent_view", None)
        registry = getattr(parent, "_child_views", None)
        if (
            type(registry) is not dict
            or registry.get(getattr(current, "_view_id", None)) is not current
        ):
            return False
        current = parent
    return False


def _public_decorator_metadata(view_instance: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """``(name, _djust_decorators)`` for every public decorated method.

    The mount frame's ``cache_config`` and ``handler_config`` are read from
    here. A class attribute that is a descriptor other than a function,
    ``staticmethod`` or ``classmethod`` is not read: that would run a
    ``@property`` or bind a class-level component on the event loop. The
    framework's own ``changed_fields`` / ``is_dirty`` properties fingerprint
    the whole view state, so two scans per mount cost four full state walks,
    and an app property that raised (an ORM read on the loop) made the
    caller's ``except`` drop the whole config.
    """
    from djust._class_snapshot import class_fact

    # The scan of the class is kept per class (#4400); only a name the
    # instance's own dictionary shadows is read from the instance again.
    readable = class_fact(
        type(view_instance), "public_decorator_metadata", _class_decorator_metadata
    )
    own = getattr(view_instance, "__dict__", None)
    if not isinstance(own, dict) or not any(name in own for name, _ in readable):
        return [(name, decorators) for name, decorators in readable if decorators]
    found: List[Tuple[str, Dict[str, Any]]] = []
    for attr_name, decorators in readable:
        if attr_name in own:
            decorators = getattr(getattr(view_instance, attr_name, None), "_djust_decorators", None)
        if decorators:
            found.append((attr_name, decorators))
    return found


def _class_decorator_metadata(cls: type) -> Tuple[Tuple[str, Any], ...]:
    """``(name, _djust_decorators or None)`` for every public name of ``cls``
    that :func:`_public_decorator_metadata` may read (not a descriptor other
    than a function, ``staticmethod`` or ``classmethod``).

    A function's ``_djust_decorators`` is the same dict on the function and
    on the bound method, so the class answers for every instance that does
    not shadow the name.
    """
    from djust._internal.transport.parameter_metadata import _ABSENT, _METHOD_TYPES, _mro_lookup

    readable: List[Tuple[str, Any]] = []
    # dir() races a first-use class cache on a free-threaded build, and the
    # callers' ``except`` would silently drop the config (#3151).
    for attr_name in attribute_names(cls):
        if attr_name.startswith("_"):
            continue
        declared = _mro_lookup(cls, attr_name)
        if (
            declared is not _ABSENT
            and type(declared) not in _METHOD_TYPES
            and _mro_lookup(type(declared), "__get__") is not _ABSENT
        ):
            continue
        decorators = getattr(getattr(cls, attr_name, None), "_djust_decorators", None)
        readable.append((attr_name, decorators or None))
    return tuple(readable)


#: How often a deferred SSE push re-checks that the client is draining (#3809).
#: A pause between checks only while the client is backlogged; nothing asserts on it.
_BACKLOG_POLL_S = 0.05


def _derive_missing_principal(request: Any) -> None:
    """Give an explicit mount the principal its events will have.

    A socket request has a ``user`` only when the ASGI stack put one in the
    scope. Behind a session-only stack (``DjustMiddlewareStack``) it has none,
    and an explicit mount binds its state to the request's user, so it could
    not mount at all. Every explicit event already reads its user from the
    session (``_exposure_auth.fresh_socket_request``), so the mount reads it
    the same way: mount and event then name the same principal, which the
    event check requires.

    Called after the pre-mount auth sequence and the ``on_mount`` hooks have
    passed with the request as the stack built it, so which views that stack
    admits is unchanged: a ``login_required`` or ``permission_required`` view
    is still refused there. Later gates keep judging it that way
    (``auth.core.request_as_the_stack_built_it``); the view's own code, the
    state binding, presence, rate limits and tenant resolution see the user.
    A ``user`` the stack supplied is never replaced. Without ``django.contrib.auth`` there is nothing to read
    and the binding's own refusal stands.
    """
    if getattr(request, "user", None) is not None:
        return
    from django.apps import apps

    if not apps.is_installed("django.contrib.auth"):
        return
    if getattr(request, "session", None) is None:
        return
    from django.contrib.auth import get_user

    from djust.auth.core import USER_READ_FROM_SESSION

    request.user = get_user(request)
    # The access check keeps judging this request as the stack built it
    # (``auth.core.request_as_the_stack_built_it``), wherever it is reused.
    setattr(request, USER_READ_FROM_SESSION, True)


def _take_form_reset(view: Any, frame: Dict[str, Any]) -> None:
    """Put a pending form reset on a ``noop`` frame and clear it (#4129).

    ``reset_submitted_form()`` (``_should_reset_form``) asks the browser to
    reset the submitted form after THIS turn. A rendering turn sends it on its
    render frame; a turn that renders nothing sends it here, so the reset is
    not lost and does not wait for a later, unrelated render.
    """
    if view is not None and getattr(view, "_should_reset_form", False):
        view._should_reset_form = False
        frame["reset_form"] = True
