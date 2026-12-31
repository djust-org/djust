"""
djust Security Utilities

This module provides security utilities for preventing common vulnerabilities:

- **Prototype Pollution**: Use `safe_setattr()` instead of raw `setattr()` when
  setting attributes from untrusted input (e.g., user params, state restoration).

- **Log Injection**: Use `sanitize_for_log()` to clean user input before logging
  to prevent log injection attacks and terminal escape sequence injection.

- **Information Disclosure**: Use `handle_exception()` to both log and create
  error responses that respect DEBUG mode and don't leak sensitive information.

Example Usage:
    from djust.security import safe_setattr, sanitize_for_log, handle_exception

    # Safe attribute setting (blocks __proto__, __class__, etc.)
    for key, value in user_params.items():
        safe_setattr(obj, key, value)

    # Safe logging (strips control chars, truncates)
    logger.info("User searched for: %s", sanitize_for_log(user_query))

    # Handle exception (logs + creates safe response in one call)
    response = handle_exception(exception, error_type="event", event_name="click")
"""

from typing import TYPE_CHECKING, Any

from .attribute_guard import (
    safe_setattr,
    is_safe_attribute_name,
    DANGEROUS_ATTRIBUTES,
    AttributeSecurityError,
)
from .log_sanitizer import (
    sanitize_for_log,
    sanitize_dict_for_log,
    DjustLogSanitizerFilter,
    MAX_LOG_LENGTH,
)
from .error_handling import (
    build_error_frame,
    create_safe_error_response,
    safe_error_message,
    handle_exception,
)
from .event_guard import is_safe_event_name
from .json_script import escape_json_for_script
from .mount import (
    ViewResolution,
    available_liveview_names,
    is_view_path_allowed,
    resolve_view_class,
    validate_mount_url,
)

__all__ = [
    # Attribute guard
    "safe_setattr",
    "is_safe_attribute_name",
    "DANGEROUS_ATTRIBUTES",
    "AttributeSecurityError",
    # Log sanitizer
    "sanitize_for_log",
    "sanitize_dict_for_log",
    "DjustLogSanitizerFilter",
    "MAX_LOG_LENGTH",
    # Error handling
    "build_error_frame",
    "create_safe_error_response",
    "safe_error_message",
    "handle_exception",
    # Event guard
    "is_safe_event_name",
    # Script-safe JSON
    "escape_json_for_script",
    # Secure mount resolution (F22 unsafe reflection + F23 URL traversal)
    "ViewResolution",
    "available_liveview_names",
    "is_view_path_allowed",
    "resolve_view_class",
    "validate_mount_url",
    # Lifetime of the signed client snapshot (resolved lazily)
    "get_max_age",
    "DEFAULT_MAX_AGE",
]

if TYPE_CHECKING:  # static-analysis only; the runtime import stays lazy (see _MOVED)
    from djust._internal.exposure.snapshots import DEFAULT_MAX_AGE, get_max_age

#: Names served from the module that now owns them. Lazy: that module imports
#: the exposure contract, which this package must not load at import time.
_MOVED = {
    "get_max_age": "djust._internal.exposure.snapshots",
    "DEFAULT_MAX_AGE": "djust._internal.exposure.snapshots",
}


def __getattr__(name: str) -> Any:  # PEP 562
    moved = _MOVED.get(name)
    if moved is not None:
        import importlib

        return getattr(importlib.import_module(moved), name)
    from .._removed_settings import refuse_removed_name

    refuse_removed_name(__name__, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
