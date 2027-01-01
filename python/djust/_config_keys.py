"""The keys ``DJUST_CONFIG`` accepts, and the refusal of any other.

``DJUST_CONFIG`` is one dictionary read by many parts of djust. A misspelled key
used to be ignored without a word, so ``{"max_mesage_size": 65536}`` left the
default limit in place and ``{"TENANT_STRICT_MOD": True}`` said nothing. Startup
now fails and names the nearest known key.

A key of :attr:`djust.config.LiveViewConfig._defaults` is known by being there.
:data:`OPTIONAL_KEYS` and :data:`SUBSYSTEM_KEYS` hold the keys with no default in
that table. ``test_config_keys.py`` compares both with the keys the code reads
and the keys the documentation names.
"""

from __future__ import annotations

import difflib
from typing import Any, Optional

#: Keys with no entry in the defaults table, read through ``djust.config``.
OPTIONAL_KEYS: frozenset[str] = frozenset(
    {
        "bug_capture_inline_limit",
        "bug_capture_store",
        "clock_workers",
        "extensions",
        "filter_bridge_warm",
        "live_queries",
        "live_queries_pg_notify",
        "live_queries_scope_columns",
        "profiler_enabled",
        "suppress_checks",
        "theme",
    }
)

#: Keys a subsystem reads for itself through ``get_djust_config()``.
SUBSYSTEM_KEYS: frozenset[str] = frozenset(
    {
        "ACCOUNTS",
        # State backend
        "STATE_BACKEND",
        "REDIS_URL",
        "REDIS_KEY_PREFIX",
        "SESSION_TTL",
        "STATE_SIZE_WARNING_KB",
        "COMPRESSION_ENABLED",
        "COMPRESSION_LEVEL",
        "COMPRESSION_THRESHOLD_KB",
        # Presence
        "PRESENCE_BACKEND",
        "PRESENCE_CLEANUP_INTERVAL",
        "PRESENCE_REDIS_PREFIX",
        "PRESENCE_REDIS_URL",
        # Shared Room Clocks (#4531)
        "CLOCK_REDIS_URL",
        # Tenancy
        "TENANT_AUDIT_BACKEND",
        "TENANT_AUDIT_CALLBACK",
        "TENANT_CONTEXT_NAME",
        "TENANT_CSP_DEFAULT",
        "TENANT_CUSTOM_RESOLVER",
        "TENANT_DEFAULT",
        "TENANT_HEADER",
        "TENANT_JWT_CLAIM",
        "TENANT_MAIN_DOMAIN",
        "TENANT_PATH_EXCLUDE",
        "TENANT_PATH_POSITION",
        "TENANT_REQUIRED",
        "TENANT_RESOLVER",
        "TENANT_SECURITY_HEADERS",
        "TENANT_SESSION_KEY",
        "TENANT_STRICT_MODE",
        "TENANT_SUBDOMAIN_EXCLUDE",
        # Progressive web app
        "PWA_BACKGROUND_COLOR",
        "PWA_CACHE_DURATION",
        "PWA_CACHE_NAME",
        "PWA_CACHE_STRATEGY",
        "PWA_CATEGORIES",
        "PWA_DESCRIPTION",
        "PWA_DIR",
        "PWA_DISPLAY",
        "PWA_ENABLE_BACKGROUND_SYNC",
        "PWA_ENABLE_PUSH_NOTIFICATIONS",
        "PWA_EXCLUDE_PATTERNS",
        "PWA_ICONS",
        "PWA_LANG",
        "PWA_NAME",
        "PWA_OFFLINE_PAGE",
        "PWA_OFFLINE_STORAGE",
        "PWA_ORIENTATION",
        "PWA_PRECACHE_URLS",
        "PWA_SCOPE",
        "PWA_SCREENSHOTS",
        "PWA_SHORTCUTS",
        "PWA_SHORT_NAME",
        "PWA_START_URL",
        "PWA_SYNC_ENDPOINT",
        "PWA_THEME_COLOR",
        "PWA_VERSION",
    }
)

#: Top-level ``DJUST_*`` Django settings (outside ``DJUST_CONFIG``) that djust
#: reads directly from ``django.conf.settings`` (#4516).
#:
#: ``test_config_keys.py`` pins this set in both directions: every top-level
#: ``settings.DJUST_*`` read in ``python/djust/`` must appear here, and every
#: name here must be read somewhere in ``python/djust/``. Secrets (encryption
#: keys, webhook secrets, DB URLs) and registries stay top-level deliberately so
#: ``LiveViewConfig.as_dict()`` never holds them.
TOP_LEVEL_SETTINGS: frozenset[str] = frozenset(
    {
        # Security, origins & access
        "DJUST_ALLOWED_ORIGINS",
        "DJUST_ALLOW_MISSING_ORIGIN",
        "DJUST_ALLOW_MISSING_PROTOCOL",
        "DJUST_API_OPENAPI_PUBLIC",
        "DJUST_BUG_CAPTURE_PROD_OPT_IN",
        "DJUST_LIVE_RENDER_ALLOWED_MODULES",
        "DJUST_S3_WEBHOOK_SECRET",
        "DJUST_SENSITIVE_FIELDS",
        "DJUST_TRUSTED_PROXIES",
        "DJUST_TRUSTED_PROXY_COUNT",
        # State storage, persistence & exposure
        "DJUST_AUTOMATIC_STATE",
        "DJUST_AUTOMATIC_STATE_MAX_KB",
        "DJUST_AUTOMATIC_STATE_WARN_KB",
        "DJUST_EXPLICIT_STATE_SAVE_TIMEOUT",
        "DJUST_IGNORED_WRITE_TABLES",
        "DJUST_REFRESH_ON_ANY_WRITE",
        "DJUST_SERVER_STATE_MAX_AGE",
        "DJUST_STATE_SAVE_INTERVAL",
        "DJUST_STATE_SNAPSHOT_ENABLED",
        "DJUST_STATE_SNAPSHOT_MAX_AGE",
        "DJUST_STATE_STORE",
        "DJUST_STATE_STORE_DATABASE",
        "DJUST_STATE_STORE_KEYS",
        "DJUST_STATE_STORE_STRICT",
        "DJUST_UNSUPPLIED_NAMES",
        # Transport, streaming & workers
        "DJUST_ASGI_WORKERS",
        "DJUST_EXPOSE_TIMING",
        "DJUST_LAZY_CHUNK_QUEUE_MAX",
        "DJUST_NOTIFY_DATABASE_URL",
        "DJUST_SSE_MAX_SESSIONS_PER_CLIENT",
        "DJUST_SSE_MAX_SESSIONS_TOTAL",
        "DJUST_WS_PATH",
        # Assets, SBOM & static
        "DJUST_ALLOWED_EXTERNAL_ORIGINS",
        "DJUST_ALLOW_EXTERNAL_ASSETS",
        "DJUST_ASSET_MANIFESTS",
        "DJUST_AUDIO_STATIC_ORIGINS",
        "DJUST_CLIENT_JS_MINIFIED",
        "DJUST_SBOM_NAME",
        "DJUST_SBOM_PATH",
        "DJUST_TRACK_STATIC_COMPARE_URLS",
        # Components, theming, widgets & templates
        "DJUST_COMPONENTS_BADGE_SR_LABEL",
        "DJUST_COMPONENTS_ICON_SETS",
        "DJUST_TEMPLATE_GLOBALS",
        "DJUST_THEMES",
        "DJUST_THEMING_DOCS_URL",
        "DJUST_THEMING_GALLERY_PUBLIC",
        "DJUST_WIDGETS",
    }
)


def known_keys() -> frozenset[str]:
    """Every key ``DJUST_CONFIG`` accepts, whatever the project's CSS framework."""
    from .config import LiveViewConfig

    return OPTIONAL_KEYS | SUBSYSTEM_KEYS | frozenset(LiveViewConfig._defaults)


def misplaced_config_key(key: Any) -> Optional[str]:
    """The top-level ``DJUST_*`` setting a misplaced ``DJUST_CONFIG`` key belongs to.

    Returns ``None`` when ``key`` is not a top-level djust setting (or is already
    a valid ``DJUST_CONFIG`` key). Matches both the full setting name
    (``"DJUST_STATE_STORE"``, any case) and the ``DJUST_``-stripped form
    (``"state_store"``, any case) for every name in :data:`TOP_LEVEL_SETTINGS`.
    """
    if not isinstance(key, str):
        return None
    if key in known_keys():
        return None
    from ._removed_settings import MISPLACED_CONFIG_KEYS

    lowered = key.lower()
    if lowered in MISPLACED_CONFIG_KEYS:
        return MISPLACED_CONFIG_KEYS[lowered]
    for setting_name in TOP_LEVEL_SETTINGS:
        if (
            lowered == setting_name.lower()
            or lowered == setting_name.removeprefix("DJUST_").lower()
        ):
            return setting_name
    return None


def unknown_key_problems(config: Any, setting: str = "DJUST_CONFIG") -> list[str]:
    """One line per key of ``settings.<setting>`` that djust does not read.

    A key :mod:`djust._removed_settings` refuses is left to it: its message
    names the replacement. The section of a custom CSS framework
    (``{"css_framework": "bulma", "bulma": {...}}``) is known by its name.
    """
    from ._removed_settings import (
        REMOVED_CONFIG_KEYS,
        REMOVED_CONFIG_VALUES,
    )

    if config is None:
        return []
    if not isinstance(config, dict):
        return ["%s must be a dictionary, not %s." % (setting, type(config).__name__)]
    known = known_keys()
    problems = []
    for key in config:
        if key in known or key == config.get("css_framework"):
            continue
        if key in REMOVED_CONFIG_KEYS or key in REMOVED_CONFIG_VALUES:
            continue
        if misplaced_config_key(key) is not None:
            continue
        problems.append("%s[%r] is not a djust setting%s" % (setting, key, _advice(key, known)))
    return problems


def _iter_unrecognized_top_level_djust_names(settings_obj: Any) -> list[str]:
    """Sorted uppercase ``DJUST_*`` attributes on ``settings_obj`` that are neither
    ``DJUST_CONFIG``, a known top-level setting, nor a removed flat setting."""
    from ._class_snapshot import attribute_names
    from ._removed_settings import REMOVED_FLAT_SETTINGS

    known_top = TOP_LEVEL_SETTINGS | frozenset(REMOVED_FLAT_SETTINGS) | {"DJUST_CONFIG"}
    found: list[str] = []
    for name in sorted(attribute_names(settings_obj)):
        if not name.startswith("DJUST_") or name != name.upper():
            continue
        if name in known_top:
            continue
        if hasattr(settings_obj, name):
            found.append(name)
    return found


def _classify_top_level_djust_name(name: str) -> tuple[str, str]:
    """Classify an unrecognized top-level ``DJUST_*`` setting name.

    Returns ``(kind, message)`` where ``kind`` is:
    - ``"misplaced_config"``: ``DJUST_<KEY>`` where ``<KEY>`` belongs inside ``DJUST_CONFIG``
    - ``"typo"``: close spelling match to a known top-level or removed ``DJUST_*`` setting
    - ``"unknown"``: unrecognized ``DJUST_*`` attribute with no close match
    """
    from ._removed_settings import REMOVED_FLAT_SETTINGS

    known_by_lower = {k.lower(): k for k in known_keys()}
    stripped = name.removeprefix("DJUST_").lower()
    if stripped in known_by_lower:
        canonical = known_by_lower[stripped]
        return (
            "misplaced_config",
            "settings.%s is not a top-level setting; use DJUST_CONFIG[%r]." % (name, canonical),
        )

    candidates = sorted(TOP_LEVEL_SETTINGS | frozenset(REMOVED_FLAT_SETTINGS))
    close = difflib.get_close_matches(name, candidates, n=1, cutoff=0.80)
    if close:
        target = close[0]
        if target in REMOVED_FLAT_SETTINGS:
            return (
                "typo",
                "settings.%s is not a djust setting; did you mean %s?"
                % (name, REMOVED_FLAT_SETTINGS[target]),
            )
        return (
            "typo",
            "settings.%s is not a djust setting; did you mean settings.%s?" % (name, target),
        )

    return (
        "unknown",
        "settings.%s is not a recognized djust setting." % name,
    )


def misplaced_top_level_problems(settings_obj: Any) -> list[str]:
    """Startup refusal lines for ``DJUST_CONFIG`` keys set at the top level
    (``DJUST_LIVE_QUERIES``).

    A name that only resembles one of djust's is not refused: ``DJUST_SITE_NAME`` may be the
    project's own, and nothing tells it from a misspelling. ``djust.C048`` warns about it.
    """
    problems: list[str] = []
    for name in _iter_unrecognized_top_level_djust_names(settings_obj):
        kind, message = _classify_top_level_djust_name(name)
        if kind == "misplaced_config":
            problems.append(message)
    return problems


def unrecognized_top_level_settings(settings_obj: Any) -> list[tuple[str, str, str]]:
    """Every unrecognized top-level ``DJUST_*`` setting on ``settings_obj`` for
    system check ``djust.C048``: ``(name, message, hint)``."""
    own = (
        "If it is a setting of your own, rename it outside the DJUST_ prefix or silence djust.C048."
    )
    results: list[tuple[str, str, str]] = []
    for name in _iter_unrecognized_top_level_djust_names(settings_obj):
        kind, message = _classify_top_level_djust_name(name)
        if kind == "misplaced_config":
            hint = message
        elif kind == "typo":
            hint = "%s %s" % (message, own)
        else:
            hint = (
                "Check the spelling against DJUST_CONFIG and djust's top-level DJUST_* "
                "settings. %s" % own
            )
        results.append((name, "settings.%s is not a recognized djust setting." % name, hint))
    return results


def _advice(key: Any, known: frozenset[str]) -> str:
    """The end of the message: the nearest known key, or where the key can live."""
    by_lower = {name.lower(): name for name in known}
    close = difflib.get_close_matches(str(key).lower(), by_lower, n=1, cutoff=0.75)
    if close:
        return "; did you mean %r?" % by_lower[close[0]]
    return ". Delete it, or keep a setting of your own outside DJUST_CONFIG."
