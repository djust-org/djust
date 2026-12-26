"""HTTP API dispatch view for ``@event_handler(expose_api=True)`` handlers (ADR-008).

The dispatch view is a transport adapter over the existing handler pipeline. It
reuses ``validate_handler_params``, ``check_view_auth``, ``check_handler_permission``,
``_snapshot_assigns``/``_compute_changed_keys``, and ``DjangoJSONEncoder`` — the
exact same safety checks and serialization the WebSocket path runs.

Responses:
  200: ``{"result": <return>, "assigns": {<changed public attrs>}}``
  400: validation or JSON parse error
  401: unauthenticated (no auth class accepted the request)
  403: CSRF failed or permission denied
  404: unknown view slug, unknown handler, or handler not ``expose_api=True``
  429: rate limit exceeded
  500: handler raised an unexpected exception (logged server-side; no leak)
"""

from __future__ import annotations

import inspect
import json
import logging
from typing import Any, Callable, Dict, Iterable, Optional, cast

from asgiref.sync import async_to_sync
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from djust._log_utils import sanitize_for_log
from djust.api.auth import resolve_auth_classes
from djust.api.errors import api_error
from djust.api.registry import resolve_api_view
from djust.auth.core import check_handler_permission, check_view_auth
from djust.hooks import run_on_mount_hooks
from djust.decorators import is_push_only
from djust.rate_limit import (
    caller_key_for_request,
    http_handler_rate_check,
    reset_handler_buckets,
)
from djust.validation import validate_handler_params, validated_call_arguments
from djust.websocket import _compute_changed_keys, _snapshot_assigns

logger = logging.getLogger(__name__)


def _permission_denied(owners: tuple, exc: PermissionDenied) -> JsonResponse:
    """A 403 that never carries the exception's text (#4170).

    WebSocket and SSE answer ``PermissionDenied`` with a fixed "Permission
    denied" frame under every policy, DEBUG included (``runtime.py``); the
    HTTP API and ``@server_function`` now do the same (transport parity).
    Other error detail follows ADR-038 D-a (revised): detailed under DEBUG,
    value-free in production, through ``diagnostics_policy_allows``. The
    text goes to the server log only, through that gate (value-free for a
    nonlegacy owner outside DEBUG).
    """
    from .._exposure_diagnostics import log_failure_for

    log_failure_for(
        logger,
        owners,
        exc,
        "djust API: permission denied: %s",
        sanitize_for_log(str(exc)),
        level="info",
    )
    return api_error(403, "permission_denied", "Permission denied")


def _caller_key(request: HttpRequest) -> str:
    """Per-caller key for the HTTP API, shared with WS/SSE (F27 + F28).

    The IP fallback resolves through :func:`djust._client_ip.resolve_client_ip`
    (honoring ``DJUST_TRUSTED_PROXY_COUNT``) — identical to the WS/SSE paths —
    instead of trusting raw ``REMOTE_ADDR``. Behind a reverse proxy that closes
    F28: per-real-client buckets (no shared-proxy bucket), and no XFF spoof.
    """
    return caller_key_for_request(request)


def _rate_limit_check(request: HttpRequest, owner: Any, handler_name: str, handler: Any) -> bool:
    """Token-bucket check honoring the handler's ``@rate_limit`` settings.

    Routes through the SHARED per-caller store
    (:func:`djust.rate_limit.http_handler_rate_check`) so a caller has ONE budget
    per handler across WS, SSE, and the HTTP API (F27 — no per-transport
    summing). The caller key is the authenticated user's PK, else the anonymous
    session key, else the resolved client IP.

    Both HTTP transports now share that one helper (the page-POST fallback called
    nothing before), so this path and ``mixins/request.post`` cannot drift apart
    again on the per-handler ``@rate_limit``.

    The budget is keyed on the caller and the handler's declaration (see
    :func:`djust.rate_limit.handler_identity`), not on the name the request
    used, so one callable reachable under two names holds one budget, on every
    transport.

    Returns True if allowed, False if rate-limited.
    """
    return http_handler_rate_check(request, owner, handler_name, handler)


def reset_rate_buckets() -> None:
    """Clear rate-limit state — used by tests.

    Delegates to the shared store (:func:`djust.rate_limit.reset_handler_buckets`)
    now that WS/SSE/API share one per-caller bucket store (F27).
    """
    reset_handler_buckets()


def _is_exposed(handler: Any) -> bool:
    meta = getattr(handler, "_djust_decorators", None)
    return bool(meta and meta.get("event_handler", {}).get("expose_api"))


class _MountHalted(Exception):
    """Auth or an ``on_mount`` hook answered with a redirect: nothing was mounted."""


def _authorize_mount(view: Any, request: HttpRequest) -> None:
    """What every transport runs before ``mount()``: tenant, view auth, hooks."""
    ensure_tenant = getattr(view, "_ensure_tenant", None)
    if callable(ensure_tenant):
        ensure_tenant(request)
    # event=True: what only the view's post() runs applies here too.
    if check_view_auth(view, request, event=True) or run_on_mount_hooks(view, request):
        raise _MountHalted


def _mount_halted(request: HttpRequest) -> JsonResponse:
    """The answer where a page load would redirect: 401 for a visitor who can log
    in, 403 for one who has."""
    if getattr(getattr(request, "user", None), "is_authenticated", False):
        return api_error(403, "permission_denied", "Permission denied")
    return api_error(401, "login_required", "Authentication required")


def _instantiate_view(view_cls: type, request: HttpRequest) -> Any:
    """Create a fresh view instance for a single HTTP API call.

    Mirrors the WS consumer's setup: set ``request``, call ``mount()`` (or the
    lighter-weight ``api_mount()`` hook if the view overrides it).

    ``self._api_request`` is set to ``True`` BEFORE ``mount()`` runs so code
    in ``mount`` can branch on transport if needed. WS never sets this flag.

    View-level auth and the ``on_mount`` hooks run first, as on every other
    transport: raises ``PermissionDenied`` for a user the view refuses and
    :class:`_MountHalted` where a page load would redirect.
    """
    instance = view_cls()
    instance.request = request
    # Set the transport flag before mount so mount() can branch on it.
    instance._api_request = True
    _authorize_mount(instance, request)
    api_mount = getattr(instance, "api_mount", None)
    if callable(api_mount) and api_mount is not getattr(view_cls, "mount", None):
        _call_possibly_async(api_mount, request)
    else:
        mount = getattr(instance, "mount", None)
        if callable(mount):
            _call_possibly_async(mount, request)
    # Dirty-tracking baseline (v0.5.1) so ``is_dirty`` / ``changed_fields``
    # reflect mutations made during the handler run.
    if hasattr(instance, "_capture_dirty_baseline"):
        instance._capture_dirty_baseline()
    return instance


def _call_possibly_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    result = fn(*args, **kwargs)
    if inspect.iscoroutine(result):
        return async_to_sync(_await)(result)
    return result


async def _await(coro: Any) -> Any:
    return await coro


def _client_projection(view_instance: Any) -> Optional[Dict[str, Any]]:
    """Declared ``client=True`` values for a nonlegacy view; ``None`` for legacy.

    ADR-038: an HTTP API response's automatic ``assigns`` may carry only fields
    explicitly permitted for client use — the projection ``get_state`` returns.
    An unavailable projection (unknown policy, failing factory) yields no
    fields rather than falling back to public attributes.
    """
    from .._exposure import ExposureError, explicit_state_projection, uses_legacy_exposure

    if uses_legacy_exposure(view_instance):
        return None
    try:
        return explicit_state_projection(view_instance, "client")
    except ExposureError:
        return {}


def _public_assigns_snapshot_diff(
    view_instance: Any, changed_keys: Iterable[str]
) -> Dict[str, Any]:
    """Build the JSON-safe assigns diff from changed keys."""
    diff: Dict[str, Any] = {}
    for key in changed_keys:
        if key.startswith("_"):
            continue
        try:
            diff[key] = getattr(view_instance, key)
        except AttributeError:
            continue
    return diff


def _resolve_serializer(spec: Any, view: Any) -> Optional[Callable[..., Any]]:
    """Turn a ``serialize=`` spec into a callable; return None if unset.

    Raises ``TypeError`` if ``spec`` is a string that doesn't name a callable
    attribute on ``view``, or if ``spec`` is neither None, callable, nor str.
    """
    if spec is None:
        return None
    if isinstance(spec, str):
        method = getattr(view, spec, None)
        if not callable(method):
            raise TypeError(f"serialize={spec!r} names no callable method on {type(view).__name__}")
        return cast("Callable[..., Any]", method)
    if callable(spec):
        return cast("Callable[..., Any]", spec)
    raise TypeError(
        f"serialize must be None, a callable, or a method-name string; got {type(spec).__name__}"
    )


def _call_serializer(fn: Callable[..., Any], view: Any, return_value: Any) -> Any:
    """Call ``fn`` with arity-appropriate args; await if the result is a coroutine.

    Two shapes are supported:

    - **Bound method** (e.g. ``view.api_response`` or ``view.serialize_claims``
      resolved from a string name): ``self`` is already bound, so the remaining
      positional params are inspected. 0 positional → called as ``fn()``;
      1 positional → called as ``fn(return_value)``.
    - **Plain callable** (lambda / unbound function): 0 positional → ``fn()``;
      1 positional → ``fn(view)``; 2+ positional → ``fn(view, return_value)``.
    """
    sig = inspect.signature(fn)
    positional = [
        p for p in sig.parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    n = len(positional)

    if inspect.ismethod(fn):
        # Bound method: self is implicit; first positional maps to return_value.
        if n >= 1:
            call_args: tuple = (return_value,)
        else:
            call_args = ()
    else:
        # Plain callable: first positional maps to view, second to return_value.
        if n >= 2:
            call_args = (view, return_value)
        elif n == 1:
            call_args = (view,)
        else:
            call_args = ()

    result = fn(*call_args)
    if inspect.iscoroutine(result):
        return async_to_sync(_await)(result)
    return result


def _apply_response_transform(view: Any, handler: Any, return_value: Any) -> Any:
    """Resolve per-handler ``serialize=`` or view-level ``api_response()``; fall through otherwise.

    Resolution order (first match wins):
    1. ``@event_handler(expose_api=True, serialize=...)`` on the handler.
    2. ``api_response()`` method on the view (convention — DRY for shared shapes).
    3. Pass-through: whatever the handler returned.
    """
    metadata = getattr(handler, "_djust_decorators", {}).get("event_handler", {})
    spec = metadata.get("serialize")

    if spec is not None:
        serializer = _resolve_serializer(spec, view)
        # _resolve_serializer returns None only for a None spec; spec is
        # not None here, so it either returned a callable or raised.
        assert serializer is not None
        return _call_serializer(serializer, view, return_value)

    api_response = getattr(view, "api_response", None)
    if callable(api_response):
        return _call_serializer(api_response, view, return_value)
    if api_response is not None:
        logger.debug(
            "djust API: %s.api_response is not callable; falling through to handler return",
            type(view).__name__,
        )

    return return_value


@method_decorator(csrf_exempt, name="dispatch")
class DjustAPIDispatchView(View):
    """Single dispatch view for every ``@event_handler(expose_api=True)`` endpoint.

    Routed via :func:`djust.api.urls.api_patterns` at
    ``POST /djust/api/<view_slug>/<handler_name>/``. The ``csrf_exempt`` wrapper
    is applied because CSRF is evaluated *inside* dispatch, conditionally on the
    winning auth class's ``csrf_exempt`` flag.
    """

    http_method_names = ["post", "options"]

    def post(self, request: HttpRequest, view_slug: str, handler_name: str) -> HttpResponseBase:
        return dispatch_api(request, view_slug, handler_name)


def dispatch_api(request: HttpRequest, view_slug: str, handler_name: str) -> HttpResponseBase:
    """Functional dispatch entry point (used by both the CBV and tests)."""
    # 1. Resolve view class by slug.
    view_cls = resolve_api_view(view_slug)
    if view_cls is None:
        return api_error(404, "unknown_view", f"No djust API view registered for {view_slug!r}")

    # 2. Authenticate.
    auth_classes = resolve_auth_classes(view_cls)
    user = None
    winning_auth = None
    for auth in auth_classes:
        candidate = auth.authenticate(request)
        if candidate is not None:
            user = candidate
            winning_auth = auth
            break
    if user is None:
        return api_error(401, "unauthenticated", "Authentication required")
    request.user = user

    # 3. CSRF — only when the winning auth class is NOT csrf-exempt.
    if not getattr(winning_auth, "csrf_exempt", False):
        csrf_resp = _enforce_csrf(request)
        if csrf_resp is not None:
            return csrf_resp

    # Everything after authentication is one ``event``/``api`` turn (ADR-044):
    # turn middleware sees the API-authenticated ``request.user``.
    return _api_turn(
        request,
        view_cls,
        handler_name,
        "api",
        lambda: _dispatch_api_authenticated(request, view_slug, handler_name, view_cls),
    )


def _api_turn(
    request: HttpRequest, view_cls: type, name: str, source: str, body: Any
) -> HttpResponseBase:
    """Run an authenticated API call as one turn when app middleware is configured."""
    from ..turns import app_chain_configured

    if not app_chain_configured():
        return body()
    from .._turn_ports import run_http_turn

    return run_http_turn(
        request,
        body,
        kind="event",
        source=source,
        transport="api",
        view_class=view_cls,
        event=name if isinstance(name, str) else None,
        json_body=True,
    )


def _dispatch_api_authenticated(
    request: HttpRequest, view_slug: str, handler_name: str, view_cls: type
) -> HttpResponseBase:
    """``dispatch_api`` after authentication and CSRF (the body of its turn)."""
    # 4. Parse JSON body.
    body: Dict[str, Any]
    if not request.body:
        body = {}
    else:
        try:
            body = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # Match observability/views.py:401 — generic message, exception
            # body logged server-side only. Avoids leaking parser internals
            # (offsets, snippets of malformed input) to the client. (#1026)
            logger.exception("djust API: malformed JSON body for %s", sanitize_for_log(view_slug))
            return api_error(400, "invalid_json", "Malformed JSON body — see server logs")
    if not isinstance(body, dict):
        return api_error(400, "invalid_json", "Request body must be a JSON object")

    # 5. Instantiate the view, authorize it and run mount/api_mount.
    # ``_instantiate_view`` sets ``instance._api_request = True`` before
    # mount so mount() can branch on transport if needed.
    try:
        view = _instantiate_view(view_cls, request)
    except PermissionDenied as exc:
        return _permission_denied((view_cls,), exc)
    except _MountHalted:
        return _mount_halted(request)
    except Http404:
        # A required tenant that does not resolve.
        return api_error(404, "not_found", "Not found")
    except Exception as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view_cls,),
            exc,
            "djust API: view instantiation failed for %s",
            sanitize_for_log(view_slug),
            traceback=True,
        )
        return api_error(500, "mount_failed", "View initialization failed")

    # 6. Object-permission check (ADR-017) on the HTTP-API mount path. The view
    # is instantiated + mount()ed (step 5, so get_object()'s access-determining
    # state exists) and request is bound; enforce the object-level check here —
    # after view-level auth, before the handler runs — so a handler can't read/
    # mutate a denied object (IDOR; finding #10/#11/#12 on the API transport).
    # No-op for views without a custom get_object; fail-closed on denial / a
    # None request / any non-PermissionDenied exception (see enforce_object_permission).
    from djust.auth.core import enforce_object_permission

    try:
        enforce_object_permission(view, request)
    except PermissionDenied as exc:
        return _permission_denied((view,), exc)

    # 7. Look up handler + verify opt-in.
    handler = getattr(view, handler_name, None)
    # A @push_handler method is server-push only (#3002): it must not answer
    # differently from a method that does not exist.
    if handler is None or not callable(handler) or is_push_only(view, handler_name, handler):
        return api_error(404, "unknown_handler", f"No handler named {handler_name!r}")
    if not _is_exposed(handler):
        return api_error(
            404,
            "handler_not_exposed",
            f"Handler {handler_name!r} is not exposed via HTTP API",
        )

    # 8. Handler-level @permission_required.
    if not check_handler_permission(handler, request):
        return api_error(403, "permission_denied", "Permission denied for this handler")

    # 9. Rate limit (shared bucket key with WS, per caller).
    if not _rate_limit_check(request, view, handler_name, handler):
        return api_error(429, "rate_limited", "Rate limit exceeded for this handler")

    # 10. Parameter validation + coercion.
    validation = validate_handler_params(handler, body, handler_name)
    if not validation["valid"]:
        return api_error(
            400,
            "invalid_params",
            validation.get("error") or "Parameter validation failed",
            details={
                "expected": validation.get("expected", []),
                "provided": validation.get("provided", []),
                "type_errors": validation.get("type_errors") or [],
            },
        )
    call_args, call_kwargs = validated_call_arguments(validation)

    # 11. Snapshot pre-state. A nonlegacy view's assigns come from its
    # declared client projection, not from public attributes (ADR-038).
    pre = _snapshot_assigns(view)
    pre_client = _client_projection(view)

    # 12. Invoke the handler.
    try:
        return_value = _call_possibly_async(handler, *call_args, **call_kwargs)
    except PermissionDenied as exc:
        return _permission_denied((view,), exc)
    except Exception as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "djust API handler raised: slug=%s handler=%s",
            sanitize_for_log(view_slug),
            sanitize_for_log(handler_name),
            traceback=True,
        )
        return api_error(500, "handler_error", "Handler raised an unexpected error")

    # 12b. Apply per-handler ``serialize=`` override or ``api_response()``
    # convention. Resolution order: serialize= > api_response() > passthrough.
    # Both only run on the HTTP path — the WS consumer never reaches this code.
    try:
        return_value = _apply_response_transform(view, handler, return_value)
    except PermissionDenied as exc:
        # Mirror the handler-invocation block: a PermissionDenied raised from
        # api_response() / serialize= must surface as 403, not 500.
        return _permission_denied((view,), exc)
    except TypeError as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "djust API serialize= misconfigured: slug=%s handler=%s",
            sanitize_for_log(view_slug),
            sanitize_for_log(handler_name),
            traceback=True,
        )
        return api_error(
            500,
            "serialize_error",
            "Response transform raised an unexpected error",
        )
    except Exception as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "djust API response transform raised: slug=%s handler=%s",
            sanitize_for_log(view_slug),
            sanitize_for_log(handler_name),
            traceback=True,
        )
        return api_error(500, "serialize_error", "Response transform raised an unexpected error")

    # 13. Snapshot post-state and compute diff.
    if pre_client is not None:
        post_client = _client_projection(view) or {}
        assigns_diff = {
            key: value
            for key, value in post_client.items()
            if key not in pre_client or pre_client[key] != value
        }
    else:
        post = _snapshot_assigns(view)
        changed = _compute_changed_keys(pre, post)
        assigns_diff = _public_assigns_snapshot_diff(view, changed)

    return JsonResponse(
        {"result": return_value, "assigns": assigns_diff},
        encoder=DjangoJSONEncoder,
    )


def _enforce_csrf(request: HttpRequest) -> Optional[JsonResponse]:
    """Run Django's CSRF middleware for this request.

    Returns a 403 JsonResponse on failure, or None on success.
    """
    middleware = CsrfViewMiddleware(lambda r: HttpResponse())
    # ``process_view`` is what CsrfViewMiddleware actually checks inside; it returns
    # None on success and an HttpResponseForbidden on failure.
    response = middleware.process_view(request, None, (), {})
    if response is not None:
        return api_error(403, "csrf_failed", "CSRF verification failed")
    return None


# ---------------------------------------------------------------------------
# @server_function dispatch (v0.7.0) — same-origin browser RPC.
# ---------------------------------------------------------------------------
# Responses:
#   200: ``{"result": <return>}`` — JSON-serialized via DjangoJSONEncoder
#   400: validation or JSON parse error
#   401: request.user is anonymous (session cookie missing / expired)
#   403: CSRF failed or @permission_required denied
#   404: unknown view slug, unknown function name, or function not decorated
#        with @server_function
#   429: rate limit exceeded
#   500: function raised an unexpected exception (logged; not leaked)


def _is_server_function(fn: Any) -> bool:
    meta = getattr(fn, "_djust_decorators", None)
    return bool(meta and meta.get("server_function"))


@method_decorator(csrf_exempt, name="dispatch")
class DjustServerFunctionView(View):
    """Single dispatch view for every ``@server_function`` method.

    Routed at ``POST /djust/api/call/<view_slug>/<function_name>/``. CSRF is
    evaluated *inside* :func:`dispatch_server_function` unconditionally —
    server functions are session-cookie-only; there is no auth-class
    opt-out.
    """

    http_method_names = ["post", "options"]

    def post(self, request: HttpRequest, view_slug: str, function_name: str) -> HttpResponseBase:
        return dispatch_server_function(request, view_slug, function_name)


def dispatch_server_function(
    request: HttpRequest, view_slug: str, function_name: str
) -> HttpResponseBase:
    """Functional dispatch entry point for ``@server_function`` RPC calls."""
    # 1. Resolve view class by slug — reuses the ADR-008 registry which now
    # also indexes views that only expose @server_function methods.
    view_cls = resolve_api_view(view_slug)
    if view_cls is None:
        return api_error(404, "unknown_view", f"No djust view registered for {view_slug!r}")

    # 2. CSRF — always enforced. No opt-out (server functions are same-origin).
    csrf_resp = _enforce_csrf(request)
    if csrf_resp is not None:
        return csrf_resp

    # Everything after CSRF is one ``event``/``server_function`` turn (ADR-044).
    return _api_turn(
        request,
        view_cls,
        function_name,
        "server_function",
        lambda: _dispatch_server_function_checked(request, view_slug, function_name, view_cls),
    )


def _dispatch_server_function_checked(
    request: HttpRequest, view_slug: str, function_name: str, view_cls: type
) -> HttpResponseBase:
    """``dispatch_server_function`` after CSRF (the body of its turn)."""
    # 3. Parse JSON body. Only the wrapped shape ``{"params": {...}}`` is
    # accepted — the JS client helper at
    # ``static/djust/src/48-server-functions.js`` always sends this form.
    # Rejecting flat bodies and ``{"params": {...}, "other": ...}`` shapes
    # removes the ambiguity where a caller's own field literally named
    # ``params`` would be silently unwrapped (dropping every sibling key).
    if not request.body:
        params: Dict[str, Any] = {}
    else:
        try:
            body = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # Match observability/views.py:401 — generic message, exception
            # body logged server-side only. (#1026)
            logger.exception("djust API: malformed JSON body for %s", sanitize_for_log(view_slug))
            return api_error(400, "invalid_json", "Malformed JSON body — see server logs")
        if not isinstance(body, dict):
            return api_error(400, "invalid_json", "Request body must be a JSON object")
        if not body:
            params = {}
        elif set(body.keys()) == {"params"} and isinstance(body["params"], dict):
            params = body["params"]
        else:
            return api_error(
                400,
                "invalid_body",
                'Request body must be a JSON object of the form {"params": {...}}. '
                "Received body with unexpected keys.",
            )

    # 4. Instantiate the view (authorizes it, then runs mount / api_mount).
    try:
        view = _instantiate_view(view_cls, request)
    except PermissionDenied as exc:
        return _permission_denied((view_cls,), exc)
    except _MountHalted:
        return _mount_halted(request)
    except Http404:
        # A required tenant that does not resolve.
        return api_error(404, "not_found", "Not found")
    except Exception as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view_cls,),
            exc,
            "djust server_function: view init failed for %s",
            sanitize_for_log(view_slug),
            traceback=True,
        )
        return api_error(500, "mount_failed", "View initialization failed")

    # 5. Object-permission check (ADR-017) on the @server_function mount path.
    # Same rationale as dispatch_api step 6: the view is mounted (request bound)
    # so get_object() works; enforce after view-level auth, before the function
    # runs, so a server function can't read/mutate a denied object (IDOR). No-op
    # for views without a custom get_object; fail-closed on denial.
    from djust.auth.core import enforce_object_permission

    try:
        enforce_object_permission(view, request)
    except PermissionDenied as exc:
        return _permission_denied((view,), exc)

    # 6. Resolve the attribute and gate on @server_function metadata.
    fn = getattr(view, function_name, None)
    if fn is None or not callable(fn):
        return api_error(404, "unknown_function", f"No function named {function_name!r}")
    if not _is_server_function(fn):
        return api_error(
            404,
            "not_a_server_function",
            f"{function_name!r} is not decorated with @server_function",
        )

    # 7. Handler-level @permission_required + @rate_limit (shared helpers).
    if not check_handler_permission(fn, request):
        return api_error(403, "permission_denied", "Permission denied")
    if not _rate_limit_check(request, view, function_name, fn):
        return api_error(429, "rate_limited", "Rate limit exceeded")

    # 8. Parameter validation + coercion (reuses ADR-008 validator).
    validation = validate_handler_params(fn, params, function_name)
    if not validation["valid"]:
        return api_error(
            400,
            "invalid_params",
            validation.get("error") or "Parameter validation failed",
            details={
                "expected": validation.get("expected", []),
                "provided": validation.get("provided", []),
                "type_errors": validation.get("type_errors") or [],
            },
        )
    call_args, call_kwargs = validated_call_arguments(validation)

    # 9. Invoke (supports sync + async def via _call_possibly_async).
    try:
        result = _call_possibly_async(fn, *call_args, **call_kwargs)
    except PermissionDenied as exc:
        return _permission_denied((view,), exc)
    except Exception as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "djust server_function raised: slug=%s fn=%s",
            sanitize_for_log(view_slug),
            sanitize_for_log(function_name),
            traceback=True,
        )
        return api_error(500, "function_error", "Function raised an unexpected error")

    # 11. Serialize the return value inside its own try/except so non-JSON-
    # serializable returns (e.g. ``return set()``) surface as the documented
    # 500 ``function_error`` envelope instead of escaping as an unhandled 500
    # ``http_error`` from Django's default exception handler.
    try:
        body = json.dumps({"result": result}, cls=DjangoJSONEncoder)
    except (TypeError, ValueError) as exc:
        from .._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "djust server_function return value not JSON-serializable: slug=%s fn=%s",
            sanitize_for_log(view_slug),
            sanitize_for_log(function_name),
            traceback=True,
        )
        return api_error(500, "function_error", "Return value is not JSON-serializable")

    return HttpResponse(body, content_type="application/json")
