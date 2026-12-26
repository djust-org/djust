"""
Utility functions for djust.
"""

import copy
import logging
import threading
from functools import lru_cache
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


# Template backends that honor Django's APP_DIRS app-template discovery
# (``<app>/templates/``). The stock Django backend AND djust's own Rust
# backend both subclass ``BaseEngine`` with ``app_dirname = "templates"`` and
# resolve ``APP_DIRS`` the same way. Collecting app-template dirs ONLY for the
# stock backend name silently dropped every app's templates whenever a project
# configured ``djust.template.backend.DjustTemplateBackend`` (the case the
# ``djust new`` scaffold ships) — the Rust ``resolve_template_inheritance``
# couldn't find the child template and ``{% extends %}`` pages degraded to
# fragment-only on the initial GET (#1801).
#
# ``djust.template_backend.DjustTemplateBackend`` is a back-compat shim that
# re-exports the same class, so both dotted paths are recognized. The literal
# set is only the fast path: ``is_app_dirs_template_backend`` resolves any
# other spelling (or a project subclass) through the class itself (#3307).
_APP_DIRS_TEMPLATE_BACKENDS = frozenset(
    {
        "django.template.backends.django.DjangoTemplates",
        "djust.template.backend.DjustTemplateBackend",
        "djust.template_backend.DjustTemplateBackend",
    }
)


# Only SUCCESSFUL resolutions are remembered: a backend whose import failed
# (a typo fixed mid-session by the dev server's reload, a transient import-time
# error) must be looked up again, not pinned as "not a backend".
_backend_class_cache: dict[str, type] = {}


def _resolve_backend_class(path: str) -> Optional[type]:
    """Import ``path`` and return the class, or ``None`` if it can't be resolved.

    A ``BACKEND`` that does not import is Django's ``templates.E001`` to report,
    not ours, so it is simply "not recognised" here. Anything an import can
    raise counts (``ImportError``, a ``ValueError`` from a relative ``.foo``,
    an exception at the module's import time).
    """
    cached = _backend_class_cache.get(path)
    if cached is not None:
        return cached
    from django.utils.module_loading import import_string

    try:
        cls = import_string(path)
    except Exception as exc:  # noqa: BLE001 — see docstring: any import failure means "not ours"
        from ._exposure_diagnostics import log_failure

        log_failure(logger, exc, "TEMPLATES BACKEND %r did not import", path, level="debug")
        return None
    if not isinstance(cls, type):
        return None
    _backend_class_cache[path] = cls
    return cls


def is_app_dirs_template_backend(backend: Any) -> bool:
    """True when ``TEMPLATES[...]["BACKEND"]`` names the Django or the djust backend.

    Matches by class, not by spelling (#3307): ``djust.template.backend`` and the
    ``djust.template_backend`` shim name one class, and a project subclass of
    either is the same kind of backend. djust's backend is identified by its
    ``_is_djust_template_backend`` marker so this module never imports the
    backend (which would drag in the Rust extension).
    """
    if not isinstance(backend, str):
        return False
    if backend in _APP_DIRS_TEMPLATE_BACKENDS:
        return True
    cls = _resolve_backend_class(backend)
    if cls is None:
        return False
    from django.template.backends.django import DjangoTemplates

    return issubclass(cls, DjangoTemplates) or bool(
        getattr(cls, "_is_djust_template_backend", False)
    )


def copy_default(value: Any) -> Any:
    """A copy of a declared default for one view, all the way down where that is possible.

    A default may hold what cannot be copied (a lock, a client, an open file). Then the
    container is copied and the value in it stays shared.
    """
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - any class may refuse a copy in its own way
        logger.debug("A default of type %s is copied one level deep", type(value).__name__)
    if isinstance(value, dict):
        return {key: copy_default(item) for key, item in value.items()}
    return copy.copy(value) if isinstance(value, (list, set)) else value


def is_model_list(value: Any) -> bool:
    """Check if value is a non-empty list of Django Model instances."""
    from django.db import models

    return isinstance(value, list) and len(value) > 0 and isinstance(value[0], models.Model)


def emit_one_shot_class_warning(cls: type, key: str, message: str, *args: Any) -> None:
    """Emit a logger.warning at most once per class for the given key.

    Reusable framework pattern for "framework can't help mechanically,
    tell the developer loudly". Sets a class-level sentinel attr
    ``_djust_warned_<key>`` so subsequent instances of the same class
    don't repeat the warning. Subclasses get their own sentinel via
    normal Python attribute lookup (each subclass is a distinct ``cls``),
    and the sentinel survives module reload (HVR) because the class
    object outlives the module reload.

    Use cases: snapshot truncation thresholds, missing get_object()
    on detail-view-shaped classes, deprecated decorator usage.

    Pattern from PR #1326 (snapshot truncation), canonicalized #1392.

    Args:
        cls: The class to attach the sentinel to (typically
            ``type(view_instance)``).
        key: Short identifier for the warning category (used to build the
            sentinel attr name); use ``snake_case`` and keep it stable.
        message: A ``%s``-style log format string (per djust logging rules).
        *args: Substitution args for the format string.
    """
    sentinel = f"_djust_warned_{key}"
    # Use cls.__dict__ (not getattr) so subclasses get their own sentinel
    # instead of inheriting the parent's "already warned" state.
    if cls.__dict__.get(sentinel, False):
        return
    setattr(cls, sentinel, True)
    logger.warning(message, *args)


def get_csp_nonce(request: Any) -> str:
    """
    Extract the CSP nonce from a Django request, if one is set.

    Returns the value of ``request.csp_nonce`` (set by ``django-csp``'s
    middleware when ``CSP_INCLUDE_NONCE_IN`` covers the relevant directive),
    or an empty string when:

      * ``request`` is ``None`` (call site doesn't have one, e.g. management
        command context or a unit test);
      * ``request`` is a dict (this happens when a djust template tag takes
        a context and the context isn't a full ``RequestContext``);
      * ``django-csp`` is not installed or not configured;
      * the attribute simply isn't set.

    The empty-string fallback is the key backward-compatibility contract:
    callers that format ``nonce="{nonce}"`` into their output get
    ``nonce=""`` when no nonce is available, which is equivalent to no
    nonce attribute at all under CSP's matching rules. Callers that want
    to skip the attribute entirely should check ``if nonce:`` first.

    See issue #655 (nonce-based CSP support).

    Args:
        request: A Django ``HttpRequest``, a template ``RequestContext``
            object with a ``request`` attribute, or ``None``.

    Returns:
        The nonce string, or ``""`` when no nonce is available.
    """
    if request is None:
        return ""
    # Support callers that pass a template Context instead of a request
    inner = getattr(request, "request", None)
    if inner is not None and hasattr(inner, "csp_nonce"):
        return str(getattr(inner, "csp_nonce", "") or "")
    return str(getattr(request, "csp_nonce", "") or "")


class BackendRegistry:
    """
    Generic singleton-style registry for lazily-initialised backends.

    Both ``state_backends.registry`` and ``backends.registry`` (presence)
    follow the same pattern: a module-level ``_backend`` variable, a
    ``get_backend()`` that reads config and instantiates on first call,
    ``set_backend()`` and ``reset_backend()``.  This class captures that
    pattern once.

    Args:
        config_key: The key inside ``DJUST_CONFIG`` that selects the
            backend type (e.g. ``"STATE_BACKEND"``, ``"PRESENCE_BACKEND"``).
        default_type: Value returned when the config key is absent
            (e.g. ``"memory"``).
        factory: A callable ``(backend_type: str, config: dict) -> backend``
            responsible for instantiating the concrete backend.
        name: Human-readable name for log messages (e.g. ``"state"``).
        top_level_aliases: Mapping of top-level Django setting names
            (e.g. ``"DJUST_STATE_BACKEND"``) to the ``DJUST_CONFIG`` key
            they alias (e.g. ``"STATE_BACKEND"``). When the
            ``DJUST_CONFIG`` key is absent and the top-level setting is
            present, the top-level value is merged into the config dict
            before the factory runs (#1354). URL-shaped values for the
            primary ``config_key`` (``redis://``, ``rediss://``) are
            translated to ``backend_type="redis"`` and the URL is also
            stored under the ``REDIS_URL`` config key.
        warn_on_default: Log the "falling back to in-memory" warning when
            production (``DEBUG=False``) uses the default type. ``False``
            for backends whose default is not an in-memory fallback
            (e.g. the ``django`` account backend, ADR-039).
    """

    def __init__(
        self,
        config_key: str,
        default_type: str,
        factory: Callable[[str, dict], Any],
        name: str = "backend",
        top_level_aliases: Optional[dict] = None,
        warn_on_default: bool = True,
    ):
        self._config_key = config_key
        self._default_type = default_type
        self._factory = factory
        self._name = name
        self._top_level_aliases = top_level_aliases or {}
        self._warn_on_default = warn_on_default
        self._backend: Optional[Any] = None
        # Serialises first-use creation (#3074): two threads that both saw
        # ``_backend is None`` would each build a backend, and whatever was
        # stored in the one that lost would be dropped with it.
        self._init_lock = threading.RLock()

    # URL schemes that should auto-resolve to ``backend_type="redis"``
    # when the user sets a top-level URL-shaped value via
    # ``DJUST_STATE_BACKEND``. Covered cases:
    #
    # - ``redis://``           — plain TCP, the common case
    # - ``rediss://``          — TLS-wrapped Redis
    # - ``redis+sentinel://``  — Sentinel HA (common in production)
    #
    # ``unix://`` is intentionally left out for now because the
    # downstream Redis client library accepts Unix sockets via a
    # different parameter name (``unix_socket_path`` rather than
    # ``redis_url``); supporting it cleanly is a larger change than
    # this fix can justify. Users hitting that path can still set
    # ``DJUST_CONFIG["STATE_BACKEND"] = "redis"`` plus the appropriate
    # connection kwargs explicitly. TODO: widen to ``unix://`` and
    # other forms in a follow-up issue.
    _REDIS_URL_PREFIXES = ("redis://", "rediss://", "redis+sentinel://")

    def _merge_top_level_aliases(self, cfg: dict) -> dict:
        """Layer top-level Django settings on top of the cfg dict (#1354).

        Top-level settings only fill in keys that are NOT already in
        ``DJUST_CONFIG`` — backwards-compatible. URL-shaped values for the
        primary ``config_key`` are split into ``(backend_type="redis",
        REDIS_URL=<url>)``. Recognized URL schemes are listed in
        :attr:`_REDIS_URL_PREFIXES`. Unrecognized schemes (e.g.
        typos like ``redis:/host``) fall through to the factory which
        raises a clear ``Unknown backend type: <scheme>`` error.
        """
        if not self._top_level_aliases:
            return cfg

        try:
            from django.conf import settings
        except Exception:
            return cfg

        # Copy so we don't mutate the dict returned by get_djust_config.
        merged = dict(cfg)
        for setting_name, config_key in self._top_level_aliases.items():
            if config_key in merged:
                continue  # DJUST_CONFIG wins
            if not hasattr(settings, setting_name):
                continue
            value = getattr(settings, setting_name)
            if value is None:
                continue
            # URL-shaped value for the primary backend-selector key:
            # translate to (type="redis", REDIS_URL=<value>).
            if (
                config_key == self._config_key
                and isinstance(value, str)
                and value.startswith(self._REDIS_URL_PREFIXES)
            ):
                merged[self._config_key] = "redis"
                merged.setdefault("REDIS_URL", value)
            else:
                merged[config_key] = value
        return merged

    def get(self) -> Any:
        """Return the cached backend, creating it on first call.

        Thread-safe: the first calls from several threads build ONE backend.
        """
        backend = self._backend
        if backend is not None:
            return backend
        with self._init_lock:
            if self._backend is not None:
                return self._backend
            return self._create()

    def _create(self) -> Any:
        from .config import get_djust_config

        cfg = get_djust_config()
        cfg = self._merge_top_level_aliases(cfg)
        backend_type = cfg.get(self._config_key, self._default_type)

        # Warn when production deploy silently falls back to the default
        # (typically in-memory) — common misconfig surfaced by #1354 where
        # NYC Claims set ``DJUST_STATE_BACKEND`` as a top-level setting but
        # the registry only honoured ``DJUST_CONFIG["STATE_BACKEND"]``,
        # silently downgrading to in-memory in production. Now both forms
        # are honoured (above), but if neither is set we still want a
        # production-mode warning.
        try:
            from django.conf import settings as _dj_settings

            _debug = getattr(_dj_settings, "DEBUG", True)
        except Exception:
            _debug = True
        if self._warn_on_default and not _debug and backend_type == self._default_type:
            logger.warning(
                "Falling back to in-memory %s backend in production "
                "(DEBUG=False) — multi-process deployments will lose %s "
                "across replicas. Set DJUST_CONFIG[%r] or top-level "
                "settings.DJUST_%s to configure a shared backend.",
                self._name,
                self._name,
                self._config_key,
                self._config_key,
            )

        self._backend = self._factory(backend_type, cfg)
        logger.info("Initialized %s backend: %s", self._name, backend_type)
        return self._backend

    def set(self, backend: Any) -> None:
        """Manually set the backend (useful for testing)."""
        self._backend = backend

    def reset(self) -> None:
        """Reset to force re-initialisation on next access."""
        self._backend = None


@lru_cache(maxsize=1)
def _get_template_dirs_cached() -> tuple[str, ...]:
    """
    Internal cached implementation.

    Reads from settings.TEMPLATES directly for compatibility with tests
    that modify settings. Django's template.engines singleton doesn't
    reflect settings changes after first access.
    """
    from django.conf import settings
    from pathlib import Path

    template_dirs = []

    # Step 1: Add DIRS from all TEMPLATES configs
    for template_config in settings.TEMPLATES:
        if "DIRS" in template_config:
            template_dirs.extend(template_config["DIRS"])

    # Step 2: Add app template directories for any APP_DIRS-honoring backend
    # (Django's stock backend OR djust's Rust backend — see
    # ``_APP_DIRS_TEMPLATE_BACKENDS``). Gating on the stock backend name alone
    # dropped every app's templates under djust's own backend (#1801).
    for template_config in settings.TEMPLATES:
        if is_app_dirs_template_backend(template_config.get("BACKEND")):
            if template_config.get("APP_DIRS", False):
                from django.apps import apps

                for app_config in apps.get_app_configs():
                    templates_dir = Path(app_config.path) / "templates"
                    # Use ``is_dir()`` (not ``exists()``) to match djust's own
                    # ``DjustTemplateBackend._get_template_dirs`` (the parallel
                    # APP_DIRS dir collector). ``exists()`` would wrongly include
                    # a plain file literally named ``templates`` (#1805).
                    if templates_dir.is_dir():
                        template_dirs.append(str(templates_dir))

    return tuple(str(d) for d in template_dirs)


def get_template_dirs() -> list[str]:
    """
    Get template directories from Django settings in search order.

    Returns list of template directory paths in Django's search order:
    1. DIRS from each TEMPLATES config (in order)
    2. APP_DIRS (if enabled) - searches app templates in app order

    Used internally for {% include %} tag support in Rust rendering.

    Note: Results are cached for performance. In production, template
    directories don't change at runtime so this is safe. Call
    clear_template_dirs_cache() if you need to refresh the cache.
    """
    return list(_get_template_dirs_cached())


def clear_template_dirs_cache() -> None:
    """
    Clear the template directories cache.

    Call this if you dynamically modify TEMPLATES settings and need
    the changes to be reflected in template rendering.

    Note: This is rarely needed in production since template directories
    typically don't change at runtime. Under Django's ``override_settings``
    (tests) the cache clears itself: ``_clear_template_dirs_on_setting_change``
    is connected to ``setting_changed``, so a test that pointed ``TEMPLATES``
    at a temporary directory no longer leaves every later ``template_name``
    view searching that directory ("Template not found" for an unrelated
    test file, order-dependent).
    """
    _get_template_dirs_cached.cache_clear()


def _clear_template_dirs_on_setting_change(**kwargs: Any) -> None:
    """``setting_changed`` receiver: the dirs derive from these two settings.
    Keyword-agnostic like ``mixins/context.py``'s receiver — a test that
    fires the signal bare (no ``setting``) must not raise."""
    if kwargs.get("setting") in ("TEMPLATES", "INSTALLED_APPS", None):
        clear_template_dirs_cache()


try:
    from django.core.signals import setting_changed as _setting_changed

    _setting_changed.connect(_clear_template_dirs_on_setting_change, weak=False)
except Exception:  # pragma: no cover — Django absent or signals unavailable
    pass


# ---------------------------------------------------------------------------
# Session engine (#2210)
# ---------------------------------------------------------------------------

# Engines whose sessions cannot be WRITTEN from a WebSocket, warned about once
# per process rather than once per synthesized request.
_SESSION_WRITE_WARNED: set = set()


def get_session_store_class() -> Optional[type]:
    """The ``SessionStore`` for ``settings.SESSION_ENGINE`` (#2210).

    Four places synthesized a ``request`` for the ``live_redirect`` /
    ``url_change`` paths and each imported
    ``django.contrib.sessions.backends.db.SessionStore`` **directly**, so
    ``settings.SESSION_ENGINE`` was never consulted anywhere in the package.
    A project on a cache-backed engine got a store reading a ``django_session``
    row that does not exist. Confirmed at runtime, and the failure has two
    shapes rather than the one that was reported:

    * the sessions migration HAS been run — the store finds no row and hands
      the view an **empty session**, silently;
    * it has NOT been run, which a cache-only project has no reason to do —
      the store raises ``OperationalError: no such table: django_session``.
      Django's stores load lazily, so this lands wherever the view first
      *reads* the session, not where it is constructed.

    Resolved the way ``django.contrib.sessions.middleware.SessionMiddleware``
    itself does. Cached, because ``SESSION_ENGINE`` cannot change within a
    process — except under ``override_settings``, which is why the cache is
    keyed on the setting's value rather than being a bare ``lru_cache`` on a
    no-argument function.

    Returns ``None`` when sessions are not configured or the engine will not
    import; callers leave ``request.session`` unset, which is what they did
    before when the import failed.
    """
    from django.conf import settings

    engine = getattr(settings, "SESSION_ENGINE", None)
    if not engine:
        return None
    try:
        store = _import_session_store(engine)
    except Exception:  # noqa: BLE001 - a bad SESSION_ENGINE must not 500 a render
        logger.warning(
            "[djust] SESSION_ENGINE %r could not be imported; the synthesized "
            "request will have no session",
            engine,
        )
        return None
    if engine.endswith("signed_cookies") and engine not in _SESSION_WRITE_WARNED:
        _SESSION_WRITE_WARNED.add(engine)
        # Reads work — the "session key" IS the signed payload, so the store
        # deserializes it. Writes cannot: saving mints a NEW key that only a
        # ``Set-Cookie`` header can deliver, and a WebSocket has no response to
        # put one on. Warned rather than refused, because refusing would also
        # break the reads, which are strictly better than the empty session
        # this engine got before.
        logger.warning(
            "[djust] SESSION_ENGINE is signed_cookies: session READS work on the "
            "synthesized live_redirect request, but WRITES cannot persist — there "
            "is no HTTP response to set the cookie on"
        )
    return store


@lru_cache(maxsize=8)
def _import_session_store(engine: str) -> type:
    from importlib import import_module

    return import_module(engine).SessionStore  # type: ignore[no-any-return]


def build_session_for_request(session_key: Optional[str] = None) -> Optional[Any]:
    """A session store for a synthesized request, honouring ``SESSION_ENGINE``.

    ``None`` when sessions are unavailable, so callers can leave
    ``request.session`` unset exactly as they did before #2210.
    """
    store = get_session_store_class()
    if store is None:
        return None
    return store(session_key=session_key) if session_key else store()
