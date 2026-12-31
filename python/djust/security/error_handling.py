"""
Error Handling - Safe error response generation

This module provides utilities for creating error responses that respect
DEBUG mode and don't leak sensitive information in production.

Security Considerations:
    - Never expose stack traces in production (DEBUG=False)
    - Never expose internal module/class names in production
    - Never include user parameters in error responses (data leakage)
    - Provide generic messages in production, detailed in development

Usage:
    from djust.security import create_safe_error_response

    try:
        # ... some operation
    except Exception as e:
        response = create_safe_error_response(
            exception=e,
            event_name="click",
            debug_mode=settings.DEBUG,
        )
        await self.send_json(response)
"""

import contextlib
import contextvars
import math
import traceback
from typing import Any, Dict, Iterator, Optional


# Generic error messages for production (no information leakage)
GENERIC_ERROR_MESSAGES = {
    "default": "An error occurred. Please try again.",
    "mount": "Failed to load view. Please refresh the page.",
    "event": "An error occurred processing your request.",
    "render": "Failed to display content. Please refresh the page.",
    "validation": "Invalid input. Please check your data.",
    "not_found": "The requested resource was not found.",
    "permission": "You don't have permission for this action.",
}


#: ``send_error`` context keys for developers only. They are never copied onto
#: a frame as given; ``build_error_frame`` adds ``debug_detail`` and ``hint``
#: back (and the abbreviated traceback ``_exc_info`` points at) under DEBUG.
DEBUG_ONLY_ERROR_KEYS = frozenset({"debug_detail", "hint", "_exc_info"})

#: The ``ref`` of the client event whose turn is running (#4322). An error frame
#: built while it is set answers that event: ``build_error_frame`` echoes the
#: ref, so the client settles that one request (a hook's ``pushEvent()`` outcome)
#: instead of every pending one.
_event_error_ref: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "djust_event_error_ref", default=None
)


def _exception_text(exception: BaseException) -> str:
    """``str(exception)``, or a note when that itself fails.

    An exception's text can run code: Django's ``ProtectedError`` writes the ``repr`` of model
    rows, which may query the database, and that is refused on the event loop. The failure must
    not take the place of the error being reported.
    """
    try:
        return str(exception)
    except Exception:  # noqa: BLE001 - whatever the text raised, the caller reports the original
        return "<the error text is not available>"


def _echo_event_ref(frame: Dict[str, Any]) -> Dict[str, Any]:
    """Stamp the running event's ref on ``frame`` (#4322).

    An error raised while an event's turn runs answers that event. A frame that
    names its own ref, or another source (``async``: background work started by
    the turn inherits this context), keeps what it says.
    """
    current_ref = _event_error_ref.get()
    if current_ref is not None and "ref" not in frame and frame.get("source", "event") == "event":
        frame["ref"] = current_ref
    return frame


@contextlib.contextmanager
def event_error_ref(ref: Any) -> Iterator[None]:
    """Echo ``ref`` on the error frames built inside this block (#4322).

    Only an int, or a finite float, is echoed, as the transports echo it on
    their other answers; anything else leaves error frames without a ref.
    """
    value: Optional[int] = None
    if type(ref) is int or (type(ref) is float and math.isfinite(ref)):
        value = int(ref)
    token = _event_error_ref.set(value)
    try:
        yield
    finally:
        _event_error_ref.reset(token)


def build_error_frame(error: str, **context: Any) -> Dict[str, Any]:
    """The ``{"type": "error", ...}`` frame every transport's ``send_error`` sends.

    One builder for the WebSocket consumer and the SSE session, so the
    debug-only fields are handled in one place. Every other ``context`` key is
    copied onto the frame. Under ``DEBUG`` only, it adds:

    - ``debug_detail``: the unsanitized message, when it differs from ``error``;
    - ``traceback``: the last three frames of ``context["_exc_info"]``, or of
      the exception being handled when that key is absent (pass
      ``_exc_info=(None, None, None)`` to send none);
    - ``hint``: an actionable suggestion, when one is given.
    """
    from django.conf import settings

    frame: Dict[str, Any] = {"type": "error", "error": error}
    for key, value in context.items():
        if key not in DEBUG_ONLY_ERROR_KEYS:
            frame[key] = value
    _echo_event_ref(frame)

    if getattr(settings, "DEBUG", False):
        debug_detail = context.get("debug_detail")
        if debug_detail and debug_detail != error:
            frame["debug_detail"] = debug_detail
        exc_info = context.get("_exc_info")
        if exc_info is None:
            import sys

            exc_info = sys.exc_info()
        if exc_info and exc_info[2] is not None:
            frame["traceback"] = "".join(traceback.format_tb(exc_info[2])[-3:])
        hint = context.get("hint")
        if hint:
            frame["hint"] = hint
    return frame


def safe_error_message(
    exception: Exception,
    error_type: str = "default",
    debug_mode: bool = False,
) -> str:
    """
    Generate a safe error message based on DEBUG mode.

    In debug mode, includes exception type and message.
    In production, returns a generic message.

    Args:
        exception: The exception that occurred.
        error_type: Type of error for generic message selection.
        debug_mode: Whether DEBUG mode is enabled.

    Returns:
        A safe error message string.

    Examples:
        >>> class TestError(Exception): pass
        >>> e = TestError("sensitive details")
        >>> safe_error_message(e, debug_mode=True)
        'TestError: sensitive details'
        >>> safe_error_message(e, debug_mode=False)
        'An error occurred. Please try again.'
    """
    if debug_mode:
        return f"{type(exception).__name__}: {_exception_text(exception)}"
    else:
        return GENERIC_ERROR_MESSAGES.get(error_type, GENERIC_ERROR_MESSAGES["default"])


def create_safe_error_response(
    exception: Exception,
    error_type: str = "default",
    event_name: Optional[str] = None,
    view_class: Optional[str] = None,
    debug_mode: Optional[bool] = None,
    include_traceback: bool = True,
) -> Dict[str, Any]:
    """
    Create a safe error response dictionary for WebSocket/HTTP responses.

    This function generates appropriate error responses based on DEBUG mode:
    - In DEBUG mode: Includes detailed error info for development
    - In production: Returns minimal, generic responses

    SECURITY: This function NEVER includes:
    - User parameters (prevents data reflection/leakage)
    - Internal paths or module names (in production)
    - Stack traces (in production)

    Args:
        exception: The exception that occurred.
        error_type: Type of error ("mount", "event", "render", etc.).
        event_name: Optional event name for context (DEBUG only).
        view_class: Optional view class name for context (DEBUG only).
        debug_mode: Override for Django DEBUG setting. If None, reads
                   from django.conf.settings.DEBUG.
        include_traceback: Whether to include traceback in DEBUG mode.

    Returns:
        A dictionary suitable for JSON response.

    Examples:
        >>> e = ValueError("test error")
        >>> resp = create_safe_error_response(e, debug_mode=False)
        >>> resp
        {'type': 'error', 'error': 'An error occurred. Please try again.'}
        >>> resp = create_safe_error_response(
        ...     e, error_type="event", event_name="click", debug_mode=True
        ... )
        >>> 'traceback' in resp
        True
        >>> 'event' in resp
        True
    """
    # Determine DEBUG mode
    if debug_mode is None:
        try:
            from django.conf import settings

            debug_mode = getattr(settings, "DEBUG", False)
        except Exception:
            # Django not configured, default to safe mode
            debug_mode = False

    # Base response
    response: Dict[str, Any] = {
        "type": "error",
    }

    if debug_mode:
        # Development mode: include details for debugging
        error_parts = []

        if view_class:
            error_parts.append(f"{view_class}")
        if event_name:
            error_parts.append(f".{event_name}()")

        if error_parts:
            prefix = "Error in " + "".join(error_parts) + ": "
        else:
            prefix = ""

        response["error"] = f"{prefix}{type(exception).__name__}: {_exception_text(exception)}"

        # Include traceback for debugging
        if include_traceback:
            response["traceback"] = traceback.format_exc()

        # Include event name for context
        if event_name:
            response["event"] = event_name

        # NOTE: We intentionally do NOT include params even in DEBUG mode
        # because it could leak sensitive user data in logs/responses.
        # Developers should use the debug panel for inspection instead.

    else:
        # Production mode: generic message only
        response["error"] = GENERIC_ERROR_MESSAGES.get(
            error_type, GENERIC_ERROR_MESSAGES["default"]
        )

    return response


def handle_exception(
    exception: Exception,
    error_type: str = "default",
    event_name: Optional[str] = None,
    view_class: Optional[str] = None,
    logger: Optional[Any] = None,
    log_message: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    expose_details: bool = True,
) -> Dict[str, Any]:
    """
    Handle an exception: log it appropriately and return a safe response.

    This is the recommended single entry point for exception handling.
    It automatically:
    - Determines DEBUG mode from Django settings
    - Logs details and permits DEBUG responses only when diagnostics are allowed
    - Otherwise emits a value-free log and generic response without capture

    Args:
        exception: The exception that occurred.
        error_type: Type of error ("mount", "event", "render", etc.).
        event_name: Optional event name for context.
        view_class: Optional view class name for context.
        logger: Optional logger instance. If None, uses module logger.
        log_message: Optional custom log message. Defaults to "Error occurred".
        extra: Optional extra data for logging (will be sanitized).
        expose_details: Only exact True permits exception inspection, traceback
            recording, diagnostic metadata and DEBUG details. Explicit-exposure
            callers pass False regardless of DEBUG. An inherited restricted
            diagnostic scope also denies details. This mode logs a static
            failure and returns a generic response without inspecting exception.

    Returns:
        A dictionary suitable for JSON response.

    Examples:
        >>> import logging
        >>> logger = logging.getLogger(__name__)
        >>> try:
        ...     raise ValueError("test")
        ... except Exception as e:
        ...     response = handle_exception(
        ...         e,
        ...         error_type="event",
        ...         event_name="click",
        ...         logger=logger,
        ...     )
        >>> response["type"]
        'error'
    """
    import logging as logging_module
    from djust._internal.exposure.diagnostics import (
        PROTECTED_FAILURE,
        diagnostics_allowed,
        log_failure,
        send_request_exception,
        server_exception_detail_enabled,
    )

    if expose_details is not True or not diagnostics_allowed():
        # Do not stringify the exception or pass exc_info/extra to a logger:
        # undeclared state can occur in the message, traceback and metadata.
        # This must precede observability capture as well as DEBUG selection.
        protected_logger = (
            logger if logger is not None else logging_module.getLogger("djust.security")
        )
        from djust._internal.exposure.core import ExposureConfigurationError

        if isinstance(exception, ExposureConfigurationError):
            # Framework-authored and value-free, like ``log_failure``'s same branch:
            # the operator needs the reason (an unsupported SESSION_ENGINE, #4092).
            protected_logger.error("Protected view operation failed: %s", exception)
        else:
            protected_logger.error("Protected view operation failed")
            if server_exception_detail_enabled():
                # #4180: the operator opted in to exception detail in server
                # sinks (the log and error trackers). The client answer below
                # stays generic, and the observability ring buffer is not a
                # server log, so ``record_traceback`` is not called.
                from .log_sanitizer import sanitize_for_log

                protected_parts = []
                if view_class:
                    protected_parts.append(f"view={sanitize_for_log(str(view_class))}")
                if event_name:
                    protected_parts.append(f"event={sanitize_for_log(event_name)}")
                try:
                    safe_text = sanitize_for_log(_exception_text(exception))
                except Exception:  # noqa: BLE001 — a raising __str__ must not break the error path
                    safe_text = "<unprintable exception>"
                # Through ``log_failure``, which reads the same opt-in: no raw
                # exception-carrying logger call (test_log_exposure_pin).
                log_failure(
                    protected_logger,
                    exception,
                    "%s (%s): %s: %s" if protected_parts else "%s%s: %s: %s",
                    PROTECTED_FAILURE,
                    ", ".join(protected_parts),
                    type(exception).__name__,
                    safe_text,
                    traceback=True,
                )
                send_request_exception(exception)
        # #4322: inside an event's turn the frame answers that event.
        return _echo_event_ref(
            {
                "type": "error",
                "error": GENERIC_ERROR_MESSAGES.get(error_type, GENERIC_ERROR_MESSAGES["default"]),
            }
        )

    # Determine DEBUG mode once
    try:
        from django.conf import settings

        debug_mode = getattr(settings, "DEBUG", False)
    except Exception:
        debug_mode = False

    # Get or create logger
    if logger is None:
        logger = logging_module.getLogger("djust.security")

    # Capture for observability ring buffer (AI introspection via the
    # djust Python MCP). Best-effort — must not break error handling
    # itself if the observability module is somehow broken.
    try:
        from djust.observability.tracebacks import record_traceback

        record_traceback(
            exception,
            error_type=error_type,
            event_name=event_name,
            view_class=view_class,
        )
    except Exception:  # noqa: BLE001
        pass

    # Build context for logging — sanitize to break taint chain from caller inputs.
    from .log_sanitizer import sanitize_for_log

    context_parts = []
    if view_class:
        context_parts.append(f"view={sanitize_for_log(str(view_class))}")
    if event_name:
        context_parts.append(f"event={sanitize_for_log(event_name)}")
    context = f" ({', '.join(context_parts)})" if context_parts else ""

    # Log message — sanitize to break taint chain from caller input
    msg = sanitize_for_log(log_message) if log_message else "Error occurred"

    # Always log with exc_info so handler exceptions are visible in server logs
    # regardless of DEBUG mode. Client responses stay generic in production.
    # sanitize_for_log() is applied to user-controlled values to break CodeQL taint chains;
    # DjustLogSanitizerFilter (installed in AppConfig.ready()) provides an additional layer.
    safe_exc = sanitize_for_log(_exception_text(exception))
    if debug_mode:
        if extra:
            from .log_sanitizer import sanitize_dict_for_log

            safe_extra = sanitize_dict_for_log(extra)
            logger.error(
                "%s%s: %s: %s",
                msg,
                context,
                type(exception).__name__,
                safe_exc,
                exc_info=True,
                extra={"sanitized_context": safe_extra},
            )
        else:
            logger.error(
                "%s%s: %s: %s",
                msg,
                context,
                type(exception).__name__,
                safe_exc,
                exc_info=True,
            )
    else:
        # Production: log exception type + message + traceback so developers
        # can diagnose handler errors from server logs (client response stays
        # generic via create_safe_error_response).
        logger.error(
            "%s%s: %s: %s",
            msg,
            context,
            type(exception).__name__,
            safe_exc,
            exc_info=True,
        )

    if server_exception_detail_enabled():
        # #4180: the signal fires whatever the owner's policy.
        send_request_exception(exception)

    # Create and return safe response; inside an event's turn it answers that
    # event, DEBUG detail or not (#4322).
    return _echo_event_ref(
        create_safe_error_response(
            exception=exception,
            error_type=error_type,
            event_name=event_name,
            view_class=view_class,
            debug_mode=debug_mode,
        )
    )
