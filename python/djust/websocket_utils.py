"""
Utility functions for WebSocket event handling.

Extracted from websocket.py to keep the consumer module focused on
the LiveViewConsumer and LiveViewRouter classes.
"""

import difflib
import inspect
import logging
from typing import Callable, Dict, Any, Optional

from asgiref.sync import sync_to_async
from django.core.exceptions import PermissionDenied


from ._class_snapshot import attribute_names
from .config import config as djust_config
from .decorators import is_event_handler, is_push_only
from .rate_limit import (
    ConnectionRateLimiter,
    caller_key,
    get_rate_limit_settings,
    handler_identity,
    handler_rate_check,
    ip_tracker,
)
from .security import is_safe_event_name, sanitize_for_log

logger = logging.getLogger(__name__)


def _safe_error(detailed_msg: str, generic_msg: str = "Event rejected") -> str:
    """Return detailed message in DEBUG mode, generic message in production."""
    try:
        from django.conf import settings

        if settings.DEBUG:
            return detailed_msg
    except Exception:
        pass  # Django not configured; fall back to generic (safe default)
    return generic_msg


#: The longest ``component_id`` an event may name. Component ids are attribute names or
#: server-assigned ids, far shorter than this.
MAX_COMPONENT_ID_LENGTH = 256


def component_id_refusal(params: object) -> "str | None":
    """Why an event's ``component_id`` is refused, or None to go on (#4134).

    Absent, ``None`` and ``""`` mean "no component". Anything else must be a string of
    at most ``MAX_COMPONENT_ID_LENGTH`` characters: a list (unhashable) used to raise
    an uncaught ``TypeError`` from the component lookup. Checked before the lookup,
    on every transport.
    """
    if not isinstance(params, dict) or "component_id" not in params:
        return None
    value = params["component_id"]
    if value is None or value == "":
        return None
    if type(value) is not str:
        return "component_id must be a string, not %s" % type(value).__name__
    if len(value) > MAX_COMPONENT_ID_LENGTH:
        return "component_id is longer than %s characters" % MAX_COMPONENT_ID_LENGTH
    return None


def _format_handler_not_found_error(owner_instance: object, event_name: str) -> str:
    """Build an actionable error message when no handler is found for an event.

    In DEBUG mode, suggests typo corrections, checks for private-method
    collisions, and lists available @event_handler methods.
    """
    base_msg = f"No handler found for event: {event_name}"

    try:
        from django.conf import settings

        if not settings.DEBUG:
            return base_msg
    except Exception:
        return base_msg

    cls = type(owner_instance)
    hints = []

    # 1. Typo detection — suggest similar public method names
    # A @push_handler method is server-push only and must look absent to a
    # browser, so it is never suggested (#3002).
    public_methods = [
        name
        for name in attribute_names(owner_instance)  # dir() races class writes (#3151)
        if not name.startswith("_")
        and callable(getattr(owner_instance, name, None))
        and not is_push_only(owner_instance, name, getattr(owner_instance, name, None))
    ]
    close = difflib.get_close_matches(event_name, public_methods, n=3, cutoff=0.6)
    if close:
        hints.append(f"  Did you mean: {', '.join(close)}?")

    # 2. Private-method collision — method exists with underscore prefix
    if hasattr(owner_instance, f"_{event_name}"):
        method = getattr(owner_instance, f"_{event_name}")
        if callable(method) and not is_push_only(owner_instance, f"_{event_name}", method):
            hints.append(
                f"  Found '_{event_name}' (private). "
                "Rename it to remove the leading underscore so it can be called as an event."
            )

    # 3. List available @event_handler methods on the class
    handlers = [
        name
        for name in attribute_names(owner_instance)  # dir() races class writes (#3151)
        if not name.startswith("_")
        and callable(getattr(owner_instance, name, None))
        and is_event_handler(getattr(owner_instance, name))
        and not is_push_only(owner_instance, name, getattr(owner_instance, name))
    ]
    if handlers:
        hints.append(f"  Available handlers on {cls.__name__}: {', '.join(sorted(handlers))}")

    if not hints:
        return base_msg

    return base_msg + "\n" + "\n".join(hints)


def get_handler_coerce_setting(handler: Callable[..., Any]) -> bool:
    """
    Get the coerce_types setting from a handler's @event_handler decorator.

    Args:
        handler: The event handler method

    Returns:
        True if type coercion should be enabled (default), False if disabled
    """
    from .validation import get_handler_coercion

    return get_handler_coercion(handler)


#: Public framework methods a client event must never reach, even when an override
#: carries ``@event_handler`` (see :func:`_check_event_security`).
_SERVER_ONLY_METHOD_NAMES = frozenset({"resume_wizard"})


def _check_event_security(
    handler: Callable[..., Any], owner_instance: object, event_name: str
) -> Optional[str]:
    """
    The one handler check every client-event transport runs (#4101).

    Returns None if allowed, or an error message string if blocked.
    Only @event_handler-decorated methods are allowed; the WebSocket, SSE,
    runtime, page-POST fallback, component and test-client paths all call
    this, so they cannot disagree about what a client may call.
    """
    from djust._internal.state.component_subscriptions import (
        ComponentDeclaration,
        is_component_subscription,
    )

    if is_component_subscription(handler):
        return "Component output subscription callbacks cannot be invoked as client events"
    # Server-push only, even when an override carries @event_handler.
    # _validate_event_security already treats such a handler as missing; this
    # keeps the gate closed for a caller that reaches the check directly.
    if is_push_only(owner_instance, event_name, handler):
        return "Server push handlers cannot be invoked as client events"
    # ``LiveView.server_push(handler, payload)`` is the view's own way to run a
    # push handler; a browser event named ``server_push`` would run a
    # push-only handler with a client payload. Refused by NAME
    # (a subclass that overrides ``server_push`` is still the push API) and by
    # FUNCTION (whatever name the event carries, it is the same method) (#3809).
    from .mixins.server_push import ServerPushMixin

    if event_name == "server_push" or (
        getattr(handler, "__func__", handler) is ServerPushMixin.server_push
    ):
        return "Server push methods cannot be invoked as client events"
    # Public framework methods that only server code may call (``WizardMixin.resume_wizard``,
    # #4011), refused by NAME (an override keeps the name) and by marker
    # (whatever name the event carries, it is the same method).
    if event_name in _SERVER_ONLY_METHOD_NAMES or getattr(
        getattr(handler, "__func__", handler), "_djust_server_only", False
    ):
        return "Server-only methods cannot be invoked as client events"
    if isinstance(owner_instance, ComponentDeclaration) and not is_event_handler(handler):
        return "Interactive components accept only declared event actions"

    # Only an @event_handler method is a client event, on every transport. djust
    # 2.0 removed the ``event_security`` "warn" and "open" modes that let an
    # undecorated public method run (#4101); a project that still sets them
    # fails startup (``djust._removed_settings``). The message is the same on
    # every transport; callers pass it through :func:`_safe_error`, so a
    # production client sees only "Event rejected".
    if is_event_handler(handler):
        return None
    from .components.base import BoundComponent

    # A descriptor component's methods run on its per-view proxy; name the
    # class the developer wrote.
    owner_type = (
        type(object.__getattribute__(owner_instance, "_descriptor"))
        if isinstance(owner_instance, BoundComponent)
        else type(owner_instance)
    )
    cls_name = owner_type.__name__
    return (
        f"Event '{event_name}' on {cls_name} is not decorated with "
        "@event_handler.\n"
        f"  Fix: Add the decorator:\n"
        f"    @event_handler\n"
        f"    def {event_name}(self, **kwargs):"
    )


def _ensure_handler_rate_limit(
    rate_limiter: "ConnectionRateLimiter", event_name: str, handler: Callable[..., Any]
) -> None:
    """Register per-handler rate limit into the per-connection limiter.

    LEGACY (F27): the per-handler ``@rate_limit`` is now enforced through the
    SHARED per-caller store (:func:`djust.rate_limit.handler_rate_check`), NOT
    the per-connection :class:`ConnectionRateLimiter` — opening N connections no
    longer multiplies the limit N×. This helper is retained only for backward
    compatibility of the ``websocket.py`` re-export; it is no longer called on
    the enforcement path. The per-connection limiter still owns the GLOBAL
    per-message abuse-disconnect (#17), which is untouched.
    """
    if event_name not in rate_limiter.handler_buckets:
        rl_settings = get_rate_limit_settings(handler)
        if rl_settings:
            rate_limiter.register_handler_limit(
                event_name, rl_settings["rate"], rl_settings["burst"]
            )


def _views_holding_event(owner_instance: object, root_view: Any = None) -> "list[Any]":
    """What an event on ``owner_instance`` belongs to: the owner itself, the
    views above it (a component's view, an embedded child's parents) and
    ``root_view``, the page view of the transport.

    On HTTP, every event on the page goes through the page view's ``post()``,
    whatever component or embedded view it targets, so what only ``post()``
    runs applies to all of them.
    """
    from .live_view import LiveView

    holders: "list[Any]" = [owner_instance]

    def _add(candidate: Any) -> None:
        if isinstance(candidate, LiveView) and not any(candidate is h for h in holders):
            holders.append(candidate)

    current: Any = owner_instance
    for _ in range(32):
        parent = getattr(current, "_parent_view", None)
        if parent is None and not isinstance(current, LiveView):
            parent = getattr(current, "_parent", None)  # a component's owner
        if parent is None:
            break
        _add(parent)
        current = parent
    _add(root_view)
    return holders


async def _post_only_rules_deny(owner_instance: object, root_view: Any = None) -> bool:
    """Whether what only ``post()`` runs on the HTTP request (a decorator
    applied to ``post``, a ``post()`` override that gates) refuses an event,
    on anything the event belongs to (:func:`_views_holding_event`). A cached
    lookup for views without such code; a view without a request is
    refused."""
    from .auth.core import check_event_auth, has_event_access_control

    for holder in _views_holding_event(owner_instance, root_view):
        if not has_event_access_control(type(holder)):
            continue
        request = getattr(holder, "request", None)
        if request is None:
            return True
        try:
            if await sync_to_async(check_event_auth)(holder, request) is not None:
                return True
        except PermissionDenied:
            return True
    return False


async def _validate_event_security(
    ws: Any,
    event_name: str,
    owner_instance: object,
    rate_limiter: "ConnectionRateLimiter",
    *,
    root_view: Any = None,
) -> Optional[Callable[..., Any]]:
    """Validate event name, handler existence, decorator allowlist, and per-handler rate limit.

    Shared by component and view paths. Returns the handler if all
    checks pass, or None after sending the appropriate error/close.
    ``root_view`` is the page view of the transport when ``owner_instance``
    is a component or an embedded child: what only its ``post()`` runs
    applies to every event on the page.
    """
    if not is_safe_event_name(event_name):
        safe_name = sanitize_for_log(event_name)
        logger.warning("Blocked unsafe event name: %s", safe_name)
        error_msg = f"Blocked unsafe event name: {safe_name}"
        await ws.send_error(_safe_error(error_msg))
        return None

    handler: Optional[Callable[..., Any]] = getattr(owner_instance, event_name, None)
    if is_push_only(owner_instance, event_name, handler):
        # A @push_handler method (or an override of one, which stays push-only) is callable by server push only (#3002). To a
        # browser it must be indistinguishable from a method that does not
        # exist: same refusal, same log line, no hint that it is there.
        handler = None
    if not handler or not callable(handler):
        error_msg = _format_handler_not_found_error(owner_instance, event_name)
        logger.warning("Handler not found: %s", sanitize_for_log(event_name))
        await ws.send_error(_safe_error(error_msg, "Event rejected"))
        return None

    security_error = _check_event_security(handler, owner_instance, event_name)
    if security_error:
        logger.warning("Security check failed for event %s", sanitize_for_log(event_name))
        await ws.send_error(_safe_error(security_error))
        return None

    # Per-handler @rate_limit (F27): enforce against the SHARED per-caller store
    # so a caller has ONE budget per handler regardless of how many WS/SSE
    # connections they open or which transport they use. Caller identity mirrors
    # the SSE owner-principal model (user pk / anon session key / resolved IP);
    # the IP fallback uses the transport's already-resolve_client_ip-resolved
    # ``_client_ip`` (honors DJUST_TRUSTED_PROXY_COUNT — F28).
    #
    # The per-connection ``ConnectionRateLimiter`` keeps owning the GLOBAL
    # per-message abuse-disconnect (#17, in websocket.py:receive). On a
    # per-handler rejection we still bump that connection's warning counter so a
    # single-connection per-handler flood trips should_disconnect() → close --
    # unless the handler opted into ``on_exceed="drop"`` (#3003), which only
    # drops the event: a quick honest burst must not cost the connection.
    rl_settings = get_rate_limit_settings(handler)
    if rl_settings:
        client_ip = getattr(ws, "_client_ip", None)
        owner_request = getattr(owner_instance, "request", None)
        key = caller_key(owner_request, client_ip)
        # ``handler_identity``, not ``event_name``: one callable reachable under
        # two names is one handler and holds one budget (event_name is still used
        # for the log lines below).
        if not handler_rate_check(key, handler_identity(owner_instance, handler), rl_settings):
            if rl_settings.get("on_exceed") == "drop":
                logger.debug(
                    "Per-handler rate limit exceeded for '%s' (dropped)",
                    sanitize_for_log(event_name),
                )
                await ws.send_error("Rate limit exceeded, event dropped", code="rate_limited")
                return None
            rate_limiter.warnings += 1
            logger.warning(
                "Per-handler rate limit exceeded for '%s' (warning %d/%d)",
                sanitize_for_log(event_name),
                rate_limiter.warnings,
                rate_limiter.max_warnings,
            )
            if rate_limiter.should_disconnect():
                if client_ip:
                    _rl = djust_config.get("rate_limit", {})
                    cooldown = _rl.get("reconnect_cooldown", 5) if isinstance(_rl, dict) else 5
                    ip_tracker.add_cooldown(client_ip, cooldown)
                await ws.close(code=4429)
                return None
            await ws.send_error("Rate limit exceeded, event dropped", code="rate_limited")
            return None

    # Handler-level permission check
    from .auth import check_handler_permission

    owner_request = getattr(owner_instance, "request", None)
    # If handler has @permission_required but request is missing, deny by default
    handler_meta = getattr(handler, "_djust_decorators", {})
    if handler_meta.get("permission_required") and not owner_request:
        logger.warning(
            "Permission check skipped (no request) for handler with @permission_required"
        )
        await ws.send_error("Permission denied", code="permission_denied")
        return None
    # Wrap in sync_to_async (#1648, sibling of #1638): for a @permission_required
    # handler, check_handler_permission calls user.has_perms(), which under the
    # default ModelBackend queries the DB for a non-superuser — raising
    # SynchronousOnlyOperation when called bare from this async def.
    #
    # Without @permission_required the check reads the decorator metadata and
    # returns True: no database, no hop. Calling it inline saves a thread hop
    # on the event loop for every event (#3095).
    if owner_request:
        if handler_meta.get("permission_required") is None:
            permitted = check_handler_permission(handler, owner_request)
        else:
            permitted = await sync_to_async(check_handler_permission)(handler, owner_request)
        if not permitted:
            await ws.send_error("Permission denied", code="permission_denied")
            return None

    # What only the view's post() runs on the HTTP request (a decorator
    # applied to post, a post() override that gates) is not applied at mount,
    # which Django serves with get(); it applies to every event, including
    # events on the view's components and embedded views (on HTTP they all go
    # through the page view's post()). A cached lookup for views without such
    # code.
    if await _post_only_rules_deny(owner_instance, root_view):
        await ws.send_error("Permission denied", code="permission_denied")
        return None

    # Object-level permission check (ADR-017 § Decision 7, v0.9.5-1b).
    # Re-runs on every event so a session can't bypass mount-time denial
    # by carrying a stale _object cache or by mutating the access-
    # determining state without invalidating. The check is a no-op for
    # views that don't override get_object (Decision 6 — opt-in via
    # _has_custom_get_object short-circuit).
    #
    # Per-event denial does NOT close the WS (mount-time denial does).
    # Rationale: the user is authenticated and has the role permission;
    # only this specific action against this specific object is
    # forbidden. Closing the WS would force a full reload, which is
    # wrong UX for "you can't do this here, but you can navigate
    # elsewhere." Send the error frame and let the client decide.
    #
    # The check runs on the owner AND on every view the event belongs to
    # (:func:`_views_holding_event`): a component's view, an embedded
    # child's parents and the page view. An event on a component re-renders
    # its view, so it is authorized as an event on that view is; on HTTP the
    # page view's post() runs its own object check before any component or
    # embedded child is routed to, and the live transports apply the same
    # rule.
    for holder in _views_holding_event(owner_instance, root_view):
        holder_request = (
            owner_request if holder is owner_instance else getattr(holder, "request", None)
        )
        if await _object_permission_refused(ws, holder, holder_request, handler, event_name):
            return None

    return handler


async def _object_permission_refused(
    ws: Any,
    holder: object,
    request: Any,
    handler: Callable[..., Any],
    event_name: str,
) -> bool:
    """Run the per-event object-permission check of ``holder`` for ``handler``.

    Returns ``True`` after sending the ``permission_denied`` error frame when
    the check refuses the event, ``False`` when it passes (or ``holder`` has
    no object lifecycle).

    Fail-closed on developer-code exceptions: if get_object() or
    has_object_permission() raise anything other than PermissionDenied
    (e.g., AttributeError in the developer's body), treat as denial.
    Security code should not fail-open when the auth predicate crashes.
    """
    from .auth.core import _has_custom_get_object, check_object_permission_for_event

    if request is None:
        # #1380: when a view overrides get_object() but `request` was
        # never stamped on the instance (e.g., a sticky child whose
        # parent could not propagate the request through a read-only-
        # proxy descriptor — see mixins/sticky.py), we MUST NOT silently
        # skip the per-event object-permission check. Fail closed instead.
        # Views that did not opt into the object-permission lifecycle
        # (no get_object override) keep the original no-op semantics.
        if _has_custom_get_object(holder):
            logger.warning(
                "Per-event object-permission check skipped on %s: "
                "owner_request is None (child view did not receive a "
                "request handle from parent). Failing closed.",
                type(holder).__name__,
            )
            await ws.send_error(
                "Access denied for this object.",
                code="permission_denied",
            )
            return True
        # No custom get_object → no object-permission lifecycle → fall
        # through silently (preserves the existing no-op contract).
        return False

    try:
        # Wrap in sync_to_async to mirror the mount path
        # (websocket.py _mount_page). check_object_permission calls the
        # developer's sync get_object(), which per the canonical ADR-017
        # pattern does a sync ORM read; calling it bare from this async def
        # raised SynchronousOnlyOperation, which the fail-closed catch below
        # mistranslated into a spurious "Access denied" on the first event
        # of every URL-bound LiveView (#1638).
        #
        # A view that does not override get_object() has no object
        # lifecycle: the check returns at once, with no database access,
        # so it runs inline and saves a thread hop per event (#3095).
        #
        # ``check_object_permission_for_event`` is the full check unless the view
        # lets this read-only handler reuse the object it authorized (#3967). It
        # runs in the thread too: the view's hook may read the request's user.
        if _has_custom_get_object(holder):
            await sync_to_async(check_object_permission_for_event)(holder, request, handler)
        else:
            check_object_permission_for_event(holder, request, handler)
    except PermissionDenied:
        await ws.send_error(
            "Access denied for this object.",
            code="permission_denied",
        )
        return True
    except Exception as exc:  # noqa: BLE001 — fail-closed by design
        from djust._internal.exposure.diagnostics import log_failure_for

        log_failure_for(
            logger,
            (holder,),
            exc,
            "Object-permission check raised non-PermissionDenied exception "
            "for %s on event %s; failing closed (denying)",
            holder.__class__.__name__,
            sanitize_for_log(event_name or ""),
            traceback=True,
        )
        await ws.send_error(
            "Access denied for this object.",
            code="permission_denied",
        )
        return True
    return False


async def _call_handler(
    handler: Callable[..., Any],
    params: Optional[Dict[str, Any]] = None,
    *,
    positional_args: tuple[Any, ...] = (),
) -> Any:
    """
    Call an event handler, handling both sync and async handlers.

    Args:
        handler: The event handler method (sync or async)
        params: Optional dictionary of parameters to pass to the handler.
            Note: Empty dict {} is treated as no params (falsy check).
        positional_args: Validated positional arguments. Strict call plans
            preserve positional-only arguments rather than flattening them into
            keywords. Legacy validation retains its existing keyword mapping.

    Returns:
        The result of calling the handler
    """
    if inspect.iscoroutinefunction(handler):
        # Handler is already async, call it directly. The statements it runs,
        # through its own ``sync_to_async`` calls too, are attributed to its
        # view, so a write refreshes the rows the view holds (#4112).
        from djust._internal.state.held_rows import writes_by
        from .observability.tracing import phase

        with phase("event", handler), writes_by(getattr(handler, "__self__", None)):
            return await handler(*positional_args, **(params or {}))
    else:
        # Sync handler — run via sync_to_async to avoid blocking the event
        # loop. Handlers commonly do ORM queries or other I/O. The worker
        # thread has its own DB connection, so the DEBUG SQL capture wrapper
        # is installed there too while a capture scope is active (#2961).
        from .observability.sql import run_in_capture_scope

        from .sync_turn import sync_step

        call = sync_step(getattr(handler, "__self__", None), "event", run_in_capture_scope(handler))
        return await sync_to_async(call)(*positional_args, **(params or {}))
