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
from typing import Any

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


def known_keys() -> frozenset[str]:
    """Every key ``DJUST_CONFIG`` accepts, whatever the project's CSS framework."""
    from .config import LiveViewConfig

    return OPTIONAL_KEYS | SUBSYSTEM_KEYS | frozenset(LiveViewConfig._defaults)


def unknown_key_problems(config: Any, setting: str = "DJUST_CONFIG") -> list[str]:
    """One line per key of ``settings.<setting>`` that djust does not read.

    A key :mod:`djust._removed_settings` refuses is left to it: its message
    names the replacement. The section of a custom CSS framework
    (``{"css_framework": "bulma", "bulma": {...}}``) is known by its name.
    """
    from ._removed_settings import (
        MISPLACED_CONFIG_KEYS,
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
        if isinstance(key, str) and key.lower() in MISPLACED_CONFIG_KEYS:
            continue
        problems.append("%s[%r] is not a djust setting%s" % (setting, key, _advice(key, known)))
    return problems


def _advice(key: Any, known: frozenset[str]) -> str:
    """The end of the message: the nearest known key, or where the key can live."""
    by_lower = {name.lower(): name for name in known}
    close = difflib.get_close_matches(str(key).lower(), by_lower, n=1, cutoff=0.75)
    if close:
        return "; did you mean %r?" % by_lower[close[0]]
    return ". Delete it, or keep a setting of your own outside DJUST_CONFIG."
