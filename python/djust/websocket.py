"""
WebSocket consumer for LiveView real-time updates
"""

import asyncio
import contextlib
import collections
import functools
import inspect
import json
import logging
import msgpack
import time
import uuid
import weakref
import zlib
from typing import (
    AbstractSet,
    Any,
    Awaitable,
    Callable,
    ContextManager,
    Deque,
    Dict,
    Hashable,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)
from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from ._view_hooks import call_async_result, call_hook, call_tick, is_async_hook
from . import _shared_render
from ._held_rows import recorded_child_render, rows_written
from ._background_render import (
    BackgroundRender,
    _discard_baseline,
    render_background,
    render_background_sync,
    snapshot_delivers_nothing,
)
from ._automatic_state import turn_serial
from ._protocol import (
    MOUNT_VERBS,
    PROTOCOL_CLOSE_CODE,
    PROTOCOL_FIELD,
    PROTOCOL_VERSION,
    frame_protocol_ok,
    legacy_ws_cooldown,
    reload_frame,
)
from ._render_operation import settle_render_operation
from ._child_rendering import reconcile_child_render
from . import _per_turn
from .change_detection import (
    CONTAINER_TYPES,
    AssignsSnapshot,
    changed_keys_after,
    deep_fingerprint,
    fingerprints_by_content,
    native_digest,
    warn_fingerprint_truncated,
)
from .serialization import DjangoJSONEncoder, fast_json_loads
from .validation import validate_handler_params, validated_call_arguments
from .profiler import profiler
from ._exposure_diagnostics import owned_diagnostic_scope
from .security import handle_exception, sanitize_for_log
from .config import config as djust_config
from .rate_limit import ConnectionRateLimiter, ip_tracker
from .websocket_utils import (
    _call_handler,
    _check_event_security,  # noqa: F401 - re-exported for tests
    _ensure_handler_rate_limit,  # noqa: F401 - re-exported for tests
    _post_only_rules_deny,
    _safe_error,
    _validate_event_security,
    get_handler_coerce_setting,
)
from .signals import full_html_update, liveview_server_error
from ._view_lanes import ViewLane
from ._view_slots import ViewSlot, valid_target_id
from ._outbound_buffer import OutboundBuffer, outbound_buffer_limit
from ._turn_ports import ConsumerTurnPort
from .turns import Turn, run_turn

logger = logging.getLogger(__name__)
hotreload_logger = logging.getLogger("djust.hotreload")

#: How long a presence turn's authorization covers later presence frames of the
#: same view (seconds). Cursor frames can arrive many times a second; every
#: other server turn is authorized each time.
PRESENCE_AUTH_INTERVAL_S = 5.0
#: The clock the presence throttle reads (a module global so a test can fake it).
_presence_clock = time.monotonic

# Upper bound on server_push turns queued while the session is busy (#3001).
# When exceeded the OLDEST is dropped, so the latest state always arrives.
_MAX_DEFERRED_PUSHES = 64

# Default for ``LiveViewConsumer._dispatch_async_work``'s ``event_name``: use the
# event currently being handled. ``None`` means "no event owns this work".
_CURRENT_EVENT = object()
#: ``_defer_server_push`` default: the push is for the view mounted now.
_ACTIVE_VIEW = object()


def _tenant_context(tenant: Any) -> ContextManager[Any]:
    """Bind *tenant* as the current tenant for a live dispatch (Finding #6).

    Lazily imports ``djust.tenants.middleware.tenant_context`` so the WS path
    establishes the tenant ContextVar around mount + every event/url dispatch.
    ``TenantMiddleware`` only runs on the HTTP path, so without this the
    tenant-scoped managers see ``None`` on the live path and (fail-closed)
    return empty querysets — or, pre-fix, disclosed every tenant's rows.

    Falls back to a no-op context if the tenants module is unavailable, so the
    consumer keeps working for non-tenant deployments.
    """
    try:
        from .tenants.middleware import tenant_context

        return tenant_context(tenant)
    except Exception:  # noqa: BLE001 — tenants is optional; never break the live path
        from contextlib import nullcontext

        return nullcontext()


def _binds_tenant_of(view_of: Callable[..., Any]) -> Callable[[Any], Any]:
    """Decorate a server-originated turn so it runs with its view's tenant bound.

    A push, a NOTIFY and the work they start run application code (a handler
    that queries tenant managers or publishes with ``push_to_view``) on a task
    the channel layer started, which has no tenant bound; an event handler has
    its own. ``view_of(self, *args)`` names the view the turn belongs to.
    """

    def decorate(turn: Any) -> Any:
        @functools.wraps(turn)
        async def bound(self: Any, *args: Any, **kwargs: Any) -> Any:
            with _tenant_context(getattr(view_of(self, *args), "_tenant", None)):
                return await turn(self, *args, **kwargs)

        return bound

    return decorate


def _consumer_turn(
    kind: str, source: str, *, releases_lock: bool = False, locked: bool = True
) -> Callable[[Any], Any]:
    """Run a consumer method as one turn through the turn-middleware chain (ADR-044).

    The method's first positional argument is the turn's view (the owner the
    work was addressed to). With no view there is no view code to run, so the
    method runs without a turn. ``releases_lock``: the caller holds
    ``_render_lock`` and the method releases it, so a refused turn (the method
    never ran) releases it here. ``locked``: the turn body runs under the
    render lock (a refused view is released right away, not deferred).
    """

    def decorate(method: Any) -> Any:
        @functools.wraps(method)
        async def turn_method(self: Any, view: Any, *args: Any, **kwargs: Any) -> Any:
            if view is None:
                return await method(self, view, *args, **kwargs)
            ran = False
            result: Any = None

            async def body(turn: Turn) -> None:
                nonlocal ran, result
                ran = True
                result = await method(self, view, *args, **kwargs)

            turn = Turn(
                kind,
                "ws",
                source=source,
                view=view,
                scope=getattr(self, "scope", None),
                session_id=getattr(self, "session_id", None),
                port=self,
            )
            turn._locked = locked
            try:
                await run_turn(turn, body)
            finally:
                if releases_lock and not ran:
                    self._render_lock.release()
            return result

        return turn_method

    return decorate


def _bind_tenant(tenant: Any) -> None:
    """Set the current tenant ContextVar for the live path (Finding #6).

    Used on the mount path: after the view resolves its tenant via
    ``_ensure_tenant``, bind it so ``mount()`` and the initial render — which
    run later in the same consumer task — see the correct tenant in the
    tenant-scoped managers. Cleared in :meth:`disconnect`. No-op when tenants
    is unavailable.
    """
    try:
        from .tenants.middleware import set_current_tenant

        set_current_tenant(tenant)
    except Exception:  # noqa: BLE001 — tenants is optional; never break the live path
        pass


__all__ = [
    "LiveViewConsumer",
    "_check_event_security",
    "_ensure_handler_rate_limit",
]


_IMMUTABLE_TYPES = (str, int, float, bool, type(None), bytes, tuple, frozenset)


#: How long a server-originated turn (push, tick, db_notify) waits for a busy
#: render lock before it is deferred or skipped (#560). The SSE NOTIFY turn
#: uses the same bound (#3885).
_SERVER_TURN_LOCK_WAIT_S = 0.1


def _log_flush_answer_failure(task: "asyncio.Future[Any]") -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("djust: a state flush request could not be answered")


async def _flush_states_of(consumers: List[Any], *, reason: str = "disconnect") -> None:
    """Flush the deferred save of each consumer's view, then forget it.

    Never raises: a socket closing or a view being replaced goes ahead
    whatever storage does (``ViewRuntime.flush_state`` logs its failures).
    """
    for consumer in consumers:
        runtime = getattr(consumer, "_runtime", None)
        if runtime is None or getattr(consumer, "view_instance", None) is None:
            continue
        flush = getattr(runtime, "flush_state", None)
        if flush is None:
            continue
        try:
            await flush(reason=reason)
        except Exception:  # noqa: BLE001 — teardown goes ahead whatever storage does
            logger.warning("djust: view state flush at %s failed", reason)
        finally:
            forget = getattr(runtime, "_forget_state_flush", None)
            if callable(forget):
                forget()


async def _acquire_render_lock(lock: asyncio.Lock, timeout: float) -> None:
    """``await asyncio.wait_for(lock.acquire(), timeout)``, without the timer
    when the lock is free (#3095).

    Every server push and tick takes the session's render lock this way, on
    the event loop. ``wait_for`` arms and cancels a timeout handle each time,
    which is measurable at a few thousand turns a second. When the lock is
    unlocked and nobody is queued for it, ``acquire()`` returns without
    suspending, so the timeout could never fire: take it directly. Otherwise
    (held, or a woken waiter is about to take it) keep ``wait_for``, which
    raises ``asyncio.TimeoutError`` exactly as before.
    """
    if not lock.locked():
        waiters = getattr(lock, "_waiters", ())
        if not waiters or all(w.cancelled() for w in waiters):
            await lock.acquire()
            return
    await asyncio.wait_for(lock.acquire(), timeout=timeout)


#: The view's optional upload hooks (#4312).
_UPLOAD_STARTED = "handle_upload_started"
_UPLOAD_PROGRESS = "handle_upload_progress"
_UPLOAD_FINISHED = "handle_upload_finished"
_UPLOAD_FAILED = "handle_upload_failed"


def _live_upload_entry(manager: Any, ref: Any) -> Any:
    """The entry of upload ``ref`` when it is still running (not finished, not
    failed), else None (#4312)."""
    entries = getattr(manager, "_entries", None)
    entry = entries.get(ref) if isinstance(entries, dict) else None
    if entry is None or entry.error is not None or entry.complete:
        return None
    return entry


#: Running upload-timeout tasks (#4118), held so none is collected mid-run.
_UPLOAD_EXPIRY_TASKS: Set["asyncio.Task[None]"] = set()


#: Close code for a client that cannot keep up with its outbound frames
#: (RFC 6455 "Try Again Later"; #3658, decision D12). The client reconnects
#: and resynchronises through the ordinary recovery path.
WS_CLOSE_SLOW_CONSUMER = 1013

#: How long ``close()`` waits for frames still queued in the outbound buffer
#: to reach the ASGI server before it closes anyway (#3658).
_CLOSE_FLUSH_TIMEOUT_S = 5.0


def _frame_size(frame: Tuple[Optional[str], Optional[bytes]]) -> int:
    """Bytes of an outbound ``(text, bytes)`` frame (#3658)."""
    text_data, bytes_data = frame
    if text_data is not None:
        return len(text_data.encode("utf-8"))
    return len(bytes_data or b"")


def _real_consumer(consumer: Any) -> Any:
    """The socket's own consumer, for a consumer or a view's stand-in (#3252)."""
    return getattr(consumer, "_slot_consumer", consumer)


def _is_send_after_close_error(exc: RuntimeError) -> bool:
    """True when *exc* is the ASGI server rejecting a send on a closed socket.

    uvicorn (websockets/wsproto/sansio impls alike) raises
    ``RuntimeError("Unexpected ASGI message 'websocket.send', after sending
    'websocket.close'.")`` when the app sends a frame after the close
    handshake — a benign race, not an app bug: a client that disconnects right
    after sending a frame (page reload mid-mount) leaves that frame queued in
    Channels, and the consumer processes it against a socket that is already
    closed. Daphne silently drops such sends, so this only fires on servers
    that reject them. Match on the ``'websocket.close'`` payload so unrelated
    RuntimeErrors (including uvicorn's send-before-accept rejection) still
    propagate.
    """
    return "websocket.close" in str(exc)


def _is_allowed_origin(origin: Optional[bytes], scope: Optional[Dict[str, Any]] = None) -> bool:
    """Whether a request's ``Origin`` header passes djust's Origin policy.

    ``scope`` is the request's ASGI scope; it supplies the origin the request
    was made to (scheme, ``Host``). Without it only the trusted origins
    (``DJUST_ALLOWED_ORIGINS`` / ``CSRF_TRUSTED_ORIGINS``) can match. The full
    policy, including the ``DJUST_ALLOW_MISSING_ORIGIN`` opt-out for a missing
    header, is in :mod:`djust.security.origin` (#653 CSWSH; the scheme and
    port were not compared before).
    """
    from .security.origin import missing_origin_allowed, origin_rejection, scope_origin

    if origin:
        try:
            origin_str: Optional[str] = origin.decode("ascii")
        except (UnicodeDecodeError, AttributeError):
            return False
    else:
        origin_str = None
    return (
        origin_rejection(origin_str, scope_origin(scope), allow_missing=missing_origin_allowed())
        is None
    )


def _host_in_allowed_hosts(host: str) -> bool:
    """Validate a bare hostname against ``settings.ALLOWED_HOSTS``.

    This is the single ALLOWED_HOSTS check shared by the CSWSH Origin gate
    (:func:`_is_allowed_origin`) and the WS/runtime reconstructed-request Host
    propagation (:func:`validated_host_from_scope`), so the two cannot drift
    (#1646). The policy mirrors Django's HTTP layer exactly:

      * Re-add brackets around IPv6 literals (Django stores them with brackets).
      * Empty ALLOWED_HOSTS -> localhost variants in DEBUG, REJECT in prod.
      * Otherwise defer to ``django.http.request.validate_host`` so wildcard
        (".example.com", "*") semantics match HTTP verbatim.

    ``host`` must already be stripped of scheme/port/path/userinfo (e.g. the
    output of ``urlparse(...).hostname`` or a Host header split on ":").
    """
    if not host:
        return False

    # urlparse strips the brackets from IPv6 literals, but Django's
    # ALLOWED_HOSTS / get_host() stores IPv6 addresses WITH brackets
    # (e.g. "[::1]"). Re-add them so validate_host() matches correctly.
    if ":" in host and not host.startswith("["):
        match_host = f"[{host.lower()}]"
    else:
        match_host = host.lower()

    from django.conf import settings
    from django.http.request import validate_host

    allowed_hosts = list(getattr(settings, "ALLOWED_HOSTS", []) or [])
    if not allowed_hosts:
        # Match Django's HTTP layer: in DEBUG, fall back to localhost variants.
        # In production, refuse rather than fail-open.
        if getattr(settings, "DEBUG", False):
            allowed_hosts = [".localhost", "127.0.0.1", "[::1]"]
        else:
            return False

    return bool(validate_host(match_host, allowed_hosts))


def validated_host_from_scope(
    scope: Optional[Dict[str, Any]],
) -> "tuple[Optional[str], bool]":
    """Extract the validated client Host (and secure flag) from an ASGI scope.

    Finding #26 (WS/runtime reconstructed-request host omission): the WebSocket
    ``_mount_page`` and ``ViewRuntime._build_request`` rebuild an ``HttpRequest``
    via ``RequestFactory().get(...)`` with NO ``HTTP_HOST``, so
    ``request.get_host()`` defaults to ``RequestFactory``'s ``"testserver"`` on
    the live path. Host/subdomain ``TenantResolver``\\ s then misresolve the
    tenant (None) — cross-tenant disclosure with ``STRICT_MODE=False`` or broken
    tenancy with the default. The HTTP (SSR) path uses the real request and is
    unaffected; this restores parity for the live path.

    Returns ``(host, is_secure)`` where:

      * ``host`` is the validated bare Host header value (no port stripped — a
        ``host:port`` value is passed through to ``HTTP_HOST`` so Django's
        ``get_host()`` handles it the same way it does for a real request), or
        ``None`` if the scope has no Host header OR the Host fails
        ALLOWED_HOSTS validation. ``None`` means "fall back to the current
        ``RequestFactory`` default" — so non-browser clients (curl, the Python
        ``WebsocketCommunicator``) that send no Host, and spoofed Hosts outside
        ALLOWED_HOSTS, do not break and do not gain tenant-resolution authority
        beyond what the HTTP layer grants.
      * ``is_secure`` is True when the handshake was over TLS (``scope["scheme"]``
        is ``"wss"`` / ``"https"``), so a propagated request reports
        ``request.is_secure()`` correctly too.

    Validation reuses :func:`_host_in_allowed_hosts` — the SAME ALLOWED_HOSTS
    logic the CSWSH Origin check uses — so the WS host bound here is no weaker
    and no stronger than the HTTP layer. A browser victim cannot spoof the
    handshake Host (the browser sets it); a non-browser client is bounded by
    ALLOWED_HOSTS exactly as the HTTP request would be.
    """
    if not scope:
        return None, False

    headers = dict(scope.get("headers", []) or [])
    raw_host = headers.get(b"host")
    host: Optional[str] = None
    if raw_host:
        try:
            host_str = raw_host.decode("ascii")
        except (UnicodeDecodeError, AttributeError):
            host_str = ""
        # Extract the bare domain with Django's own ``split_domain_port`` — the
        # exact parser ``HttpRequest.get_host()`` runs — so this boundary rejects
        # everything ``get_host()`` would reject (userinfo ``user@host``,
        # leading/trailing whitespace, control chars, bad characters):
        # ``split_domain_port`` returns ``("", "")`` for any host its strict
        # ``host_validation_re`` doesn't match. We must parse-then-validate
        # because ``validate_host`` alone does NOT format-validate — e.g.
        # ``"evil.com@acme.example.com"`` ``endswith(".example.com")`` and would
        # wrongly match a wildcard ALLOWED_HOSTS entry. The FULL header (incl.
        # port) is passed through to HTTP_HOST when valid so ``get_host()``
        # behaves identically to a real request (#F26 review hardening).
        if host_str:
            from django.http.request import split_domain_port

            domain, _port = split_domain_port(host_str)
            if domain and _host_in_allowed_hosts(domain):
                host = host_str

    scheme = (scope.get("scheme") or "").lower()
    is_secure = scheme in ("wss", "https")
    return host, is_secure


# F23 (#1819 traversal fix) is now implemented once in
# ``djust.security.mount.validate_mount_url`` so the WebSocket, SSE, and
# ``ViewRuntime`` mount paths share a single validator and cannot drift
# (#1646). ``_validate_mount_url`` is kept as a module-level alias because
# existing tests and call sites reference it by this name.
from .security.mount import validate_mount_url as _validate_mount_url  # noqa: E402


def _should_expose_timing() -> bool:
    """
    Whether VDOM patch responses may include server-side timing/performance data.

    Returns True if either:
      * ``settings.DEBUG`` is True (development), OR
      * ``settings.DJUST_EXPOSE_TIMING`` is True (opt-in for staging/profiling).

    Returns False in production by default. The gating is load-bearing:
    timing/performance metadata enables side-channel attacks (code-path
    differentiation by handler duration, internal handler/phase name
    disclosure, load-based DoS scheduling) when combined with CSWSH (#653).
    In debug mode the browser debug panel still receives timing via the
    ``_attach_debug_payload`` helper, which has its own DEBUG gate — this
    check only controls the *top-level* ``response["timing"]`` /
    ``response["performance"]`` fields that are visible to every client.

    Helper form (not a module constant) so ``django.test.override_settings``
    works at runtime — the function reads settings each call.

    See #654 (pentest finding 2026-04-10).
    """
    from django.conf import settings

    return bool(
        getattr(settings, "DEBUG", False) or getattr(settings, "DJUST_EXPOSE_TIMING", False)
    )


def _snapshot_assigns(
    view_instance: Any, only: Optional[AbstractSet[str]] = None
) -> Dict[str, Any]:
    """Identity + structural snapshot of public assigns for change detection.

    Uses id() for every value plus :func:`djust.change_detection.deep_fingerprint`
    for mutable containers, so an in-place mutation anywhere inside a
    dict/list/set of plain data (``self.columns["done"].append(card)``,
    ``self.items[0]["name"] = "x"``) is detected without ``copy.deepcopy``
    (#2664). Objects that are not plain containers (model instances, forms)
    are leaves compared by id(): a reassignment is seen, an in-place attribute
    write on them is not — call ``self.set_changed_keys('items')`` for that.
    Setting ``self._changed_keys`` directly does NOT help: it is excluded from
    this snapshot (``CHANGE_DETECTION_IGNORED``), so the pre/post skip still
    fires — the render-forcing mechanism is the ``_force_full_html`` flag that
    ``set_changed_keys()`` sets.

    ADR-038 E2-8: explicit views are walked the same way, deliberately. This
    snapshot only decides WHETHER a turn renders; it is never persisted or
    sent, so walking undeclared attributes discloses nothing. Narrowing it to
    declared ``state()`` fields would drop updates: ``get_context_data`` may
    read any plain attribute (an opaque dependency), and a provider's
    ``ProviderContract.tracked`` keys are ordinary view attributes. The keys
    reported are storage names (``_state_count``), not context keys;
    ``_sync_state_to_rust`` maps a change onto the rendered keys by comparing
    every context value against the previous render, not by name.
    ``test_exposure_invalidation.py`` pins both halves.

    ``only`` limits the walk to those attribute names (``_snapshot_reuse``
    refreshes the entries of a kept snapshot whose objects were replaced).
    """
    # #762: Filter framework-internal attrs so change detection doesn't fire
    # on attrs like ``template_name`` / ``http_method_names`` that the user
    # never touches.
    from .change_detection import CHANGE_DETECTION_IGNORED

    _static_skip = set(getattr(view_instance, "static_assigns", []))
    _fw_attrs: frozenset[str] = getattr(view_instance, "_framework_attrs", frozenset())
    snapshot = AssignsSnapshot()
    # The walks of exact dict / list / tuple attributes, for the sync of the
    # same turn (#3999, ``ChangedKeys``). Off with the shortcut: none kept.
    keep = snapshot.fingerprints if _per_turn.on("snapshot_fingerprints") else None
    items = list(view_instance.__dict__.items())
    # Interactive descriptors cache concrete instances in framework-owned
    # storage, but their state still participates under the public context key.
    # Snapshot only materialized bindings: discovery must not mount components.
    from ._component_subscriptions import ComponentDeclaration

    for name, bound in getattr(view_instance, "_component_bindings", {}).items():
        if isinstance(bound, ComponentDeclaration):
            items.append((name, bound))
    for k, v in items:
        if k in _fw_attrs or k in _static_skip or k in CHANGE_DETECTION_IGNORED:
            continue
        if only is not None and k not in only:
            continue
        if type(k) is not str:
            continue  # not an attribute name: nothing renders it (#4143)
        # Identity + STRUCTURAL fingerprint for mutable containers (#2664):
        # ``deep_fingerprint`` walks dict/list/tuple/set down to the leaves
        # and shares no reference with the state, so ``columns["done"]
        # .append(card)`` changes the post-snapshot. The budget bounds the
        # cost; a truncated value is conservatively treated as changed.
        vid = id(v)
        # Structural FIRST: ``_IMMUTABLE_TYPES`` holds ``tuple``, whose items
        # need not be immutable (``([1],)``), so it must be walked before the
        # value short-circuit below claims it (#2911 review, tried and reverted).
        if fingerprints_by_content(v):
            # A tuple is immutable but its ITEMS need not be (``([1],)``), so
            # it is walked like the other containers — the same set of types
            # ``_dirty_fingerprint`` and ``@computed`` walk (#2682 review). A
            # class-level component's slot (a ``BoundComponent``, #2900) is
            # walked as its State: the wrapper's id() never changes.
            # Plain data takes the native digest (#4325): one Rust walk, no
            # tree, and a list's per-row digests for the item delta. The pre
            # and post snapshots take the same kind for the same value
            # (``change_detection.native_digest`` is a function of the value).
            native = native_digest(v, rows=type(v) is list)
            content_fp: Hashable
            if native is not None:
                content_fp, truncated = native[0], False
                if keep is not None:
                    keep[vid] = (v, None, True, native[0], native[1])
            elif keep is not None and type(v) in (dict, list, tuple):
                plain: List[bool] = []
                content_fp, truncated = deep_fingerprint(v, plain=plain)
                if not truncated:
                    keep[vid] = (v, content_fp, plain[0], None, None)
            else:
                content_fp, truncated = deep_fingerprint(v)
            size = len(v) if isinstance(v, CONTAINER_TYPES) else None
            snapshot[k] = (vid, size, object() if truncated else content_fp)
            if truncated:
                warn_fingerprint_truncated(type(view_instance), k, v)
        elif isinstance(v, _IMMUTABLE_TYPES):
            snapshot[k] = v
        else:
            # For other objects, just use id — reassignment is detected,
            # in-place mutation is not (same as Phoenix LiveView).
            snapshot[k] = vid
    # Streams (#3639). ``_streams`` is a framework attribute, so the walk above
    # skips it, and a handler whose ONLY effect was ``stream_insert`` /
    # ``stream_delete`` / ``stream_prune`` / ``stream_reset`` changed nothing it
    # could see: the turn was answered ``noop`` and the row waited for the next
    # unrelated render. ``StreamsMixin`` bumps ``_stream_epoch`` on every
    # mutation that changed a stream; one int per view is the whole cost, and a
    # turn that touched no stream compares equal. Reported under the storage
    # name ``_streams`` (like ``_state_count`` above); the rendered key is
    # ``streams``, which ``_sync_state_to_rust`` finds by comparing contexts.
    stream_epoch = getattr(view_instance, "_stream_epoch", 0)
    if stream_epoch:
        snapshot["_streams"] = stream_epoch
    return snapshot


def _compute_changed_keys(pre: Dict[str, Any], post: Dict[str, Any]) -> set[str]:
    """Return set of keys that differ between two snapshots.

    Detects added, removed, and modified keys (by identity or fingerprint).
    The result carries *post*'s container walks for this turn's Rust sync
    (``change_detection.ChangedKeys``, #3999); it compares as a plain set.
    """
    changed = set()
    for k in set(pre) | set(post):
        if k not in pre or k not in post:
            changed.add(k)
        elif pre[k] != post[k]:
            changed.add(k)
    return changed_keys_after(changed, post, pre)


class _OffloadedTurn(NamedTuple):
    """What one worker-pool hop of a server-originated turn produced (#4166)."""

    failures: List[BaseException]
    applied: bool
    render: bool
    #: The hop's render: None (none ran), False (parameter contracts
    #: unavailable) or a :class:`BackgroundRender`.
    rendered: Any
    render_error: Optional[BaseException]


def _has_async_push_hook(view: Any, event: Dict[str, Any]) -> bool:
    """Whether the hook a server push names is an ``async def``.

    Only a peek, for choosing where the turn runs: whether the hook may be
    called at all is still decided by ``_prepare_server_push``.
    """
    name = event.get("handler")
    return isinstance(name, str) and is_async_hook(getattr(view, name, None))


def _resolve_skip_render(view_instance: Any) -> bool:
    """Resolve the per-turn skip-render decision — the single owner of the
    ``_skip_render`` vs ``_force_full_html`` precedence (#2834).

    Every render turn (runtime event spine, server_push, db_notify, tick, and
    both deferred-activity re-dispatch twins — ``ViewRuntime._dispatch_single_event``
    and the WS consumer's ``_dispatch_single_event``, joined in #2847) ends in
    either a render or a skip; this helper is the shared owner of that decision
    so the parallel paths cannot drift (#1646). It reads both flags and
    consumes ``_skip_render`` (resets it when set) so a stale True never leaks
    into the next turn.

    ``_force_full_html`` (#1981) ALWAYS wins over ``_skip_render``, whether
    it holds ``True`` (a full-HTML render: ``request_full_render()``, a
    restore) or ``RENDER_REQUESTED`` (``set_changed_keys()``: a forced render
    still sent as a diff, #4286): a handler that explicitly asked for a
    forced render must not be silently dropped by a concurrently-set
    ``_skip_render`` — silently dropping it is the #1646 "hatch dropped"
    class, and the flag would also leak into a later unrelated turn. This is
    the resolution ``_tick_once`` has had since #2822; before #2834 the other
    three paths resolved the same collision the opposite way. Callers that
    proceed to render consume ``_force_full_html`` on their render path (one
    render per ``set_changed_keys()``), as ``set_changed_keys``'s docstring
    (``mixins/rust_bridge.py``) documents.

    Returns True when the caller should skip its render this turn.
    """
    skip_render = getattr(view_instance, "_skip_render", False)
    force_full_html = getattr(view_instance, "_force_full_html", False)
    # The turn's public full-render request is settled now: a later
    # ``cancel_full_render()`` belongs to a later turn (#4129).
    getattr(view_instance, "__dict__", {}).pop("_djust_full_render_prior", None)
    if skip_render:
        view_instance._skip_render = False
    return bool(skip_render) and not force_full_html


def _emit_liveview_server_error(view_instance: Any, error: str, context: Dict[str, Any]) -> None:
    """Emit the liveview_server_error signal from send_error()."""
    if view_instance is not None:
        view_cls = view_instance.__class__
        view_name = f"{view_cls.__module__}.{view_cls.__qualname__}"
    else:
        view_cls = None
        view_name = ""
    liveview_server_error.send(
        sender=view_cls,
        error=error,
        view_name=view_name,
        context=context,
    )


def _emit_full_html_update(
    view_instance: Any,
    reason: str,
    event_name: Optional[str],
    html: Optional[str],
    version: int,
    patch_count: Optional[int] = None,
    context_snapshot: Optional[Dict[str, Any]] = None,
    html_snippet: Optional[str] = None,
    previous_html_snippet: Optional[str] = None,
) -> None:
    """Emit the full_html_update signal with context about why patches weren't used."""
    view_cls = view_instance.__class__
    view_name = f"{view_cls.__module__}.{view_cls.__qualname__}"
    html_size = len(html.encode("utf-8")) if html else 0
    previous_html_size = getattr(view_instance, "_previous_html_size", None)
    full_html_update.send(
        sender=view_cls,
        reason=reason,
        event_name=event_name,
        view_name=view_name,
        html_size=html_size,
        previous_html_size=previous_html_size,
        patch_count=patch_count,
        version=version,
        context_snapshot=context_snapshot,
        html_snippet=html_snippet,
        previous_html_snippet=previous_html_snippet,
    )


@reconcile_child_render()
@recorded_child_render
def render_embedded_child_html(child_view: Any) -> str:
    """Render an embedded child view's template and return its inner HTML.

    Transport-agnostic render core for the embedded-child subsystem. Re-renders
    just the child's template via Django's template engine, bypassing the
    parent's VDOM entirely. Single-sourced (ADR-022 Iter 2 Phase 2.1, the #1646
    cure) so the WS consumer (:meth:`LiveViewConsumer._render_embedded_child`)
    and :class:`~djust.runtime.ViewRuntime` share ONE implementation — including
    the security-hardened error path below — with no parallel copy to drift.
    """
    from ._exposure import ExposureError

    try:
        from .sync_turn import run_sync_step

        context = run_sync_step(child_view, "render", child_view.get_context_data)
        if "view" in context:
            raise ExposureError("Explicit child context contains a reserved name")
        from django.template import engines
        from ._include_guard import include_guard_scope
        from .templatetags.live_tags import active_parent_view

        from .templatetags.live_tags import _child_source_with_named_includes

        # #4265: a relative ``{% include "./x.html" %}`` is named against the child's file, as
        # the allowlist walker below needs (neither entry has an origin).
        template_str = _child_source_with_named_includes(child_view, child_view.get_template())
        engine = engines["django"] if "django" in engines else list(engines.all())[0]
        tmpl = engine.from_string(template_str)
        # Django's engine renders this; the template-call guard (#3880) is applied here.
        from ._dj_model_bindings import record_bindings

        with active_parent_view(child_view), include_guard_scope(), record_bindings() as bindings:
            html = tmpl.render(context)
        # Record the child's dj-model auto-allowlist from ITS own TEMPLATE
        # SOURCE — child update_model events gate against the child's
        # _dj_model_fields, and this is the child's only render path (it
        # bypasses render_with_diff). Derived from the Rust template AST
        # (Text-node literals), narrowed to the template-text bindings this
        # render executed, so rendered data never adds a field (#1646).
        if hasattr(child_view, "_record_dj_model_fields_from_source"):
            from .utils import get_template_dirs

            child_view._record_dj_model_fields_from_source(
                template_str, get_template_dirs(), rendered_bindings=bindings
            )
        return str(html)
    except Exception:  # noqa: BLE001 — no exception detail reaches the page
        raise ExposureError("Explicit child rendering unavailable") from None


def _clear_live_handles(view_instance: Any) -> None:
    """Drop the ADR-027 live handles a torn-down view's Rust state holds (#2539).

    A ``Value::Encoded`` carries the Python object it was measured from, so ``RustLiveView.state`` — which
    outlives a render and is only replaced key-by-key as values change — keeps
    a strong reference to every such object for the life of the connection.
    That is the same retention the raw-Python sidecar has, and the sidecar is
    already cleared on every sync precisely so a stale one cannot survive; this
    is the value-borne half of that discipline.

    Called at the DISCONNECT teardown rather than per render, and the
    distinction is load-bearing: ``update_state`` MERGES, so a key whose value
    did not change keeps last render's ``Value``. Clearing every render would
    strip the handle from exactly those entries and send their dotted lookups
    to an empty attribute map.

    Best-effort by construction — a teardown that raises would mask the
    disconnect — and a no-op on a build whose Rust side predates #2539.
    """
    rust_view = getattr(view_instance, "_rust_view", None)
    if rust_view is None:
        return
    # BOTH channels, because both hold `Py<PyAny>` for the life of the
    # connection and draining one leaves the objects reachable through the
    # other. The sidecar is keyed by top-level name and already has this
    # discipline per render (`set_raw_py_values` is called on every sync
    # INCLUDING the empty case, so a stale entry cannot survive); the handles
    # are the value-borne half, which no per-render call reaches.
    for name, args in (
        ("clear_live_handles", ()),
        ("set_raw_py_values", ({},)),
        ("set_render_handles", ({},)),  # #3936: the overlay holds floored handles too
    ):
        method = getattr(rust_view, name, None)
        if method is None:
            continue
        try:
            method(*args)
        except Exception:  # noqa: BLE001 — cleanup must never break a disconnect
            logger.warning("%s failed during teardown", name, exc_info=True)


def _echoed_ref(data: Dict[str, Any]) -> Dict[str, int]:
    """``{"ref": n}`` for a refused frame's numeric ref, else ``{}``.

    Only an int or float ref is echoed, as an int. A non-finite one cannot be,
    and the refusal still answers the frame without a ref.
    """
    ref = data.get("ref")
    if type(ref) is int or type(ref) is float:
        try:
            return {"ref": int(ref)}
        except (ValueError, OverflowError):
            pass
    return {}


def broadcast_render_text(
    patches_json: str, version: int, target_id: Optional[str], effects: List[Dict[str, Any]]
) -> str:
    """The broadcast ``render`` frame as text, with the Rust patch JSON spliced in.

    Parses to exactly ``render_frame(patches=..., version=..., broadcast=True,
    source="broadcast"[, target_id=...], effects=...)``: no ``fast_json_loads`` +
    ``json.dumps`` round trip of the patches on the event loop (#3658 keeps it).
    """
    return (
        '{"type":"render","patches":%s,"version":%d,"broadcast":true,'
        '"source":"broadcast"%s,"effects":%s}'
    ) % (
        patches_json,
        version,
        ',"target_id":' + json.dumps(target_id) if target_id else "",
        json.dumps(effects, cls=DjangoJSONEncoder) if effects else "[]",
    )


class LiveViewConsumer(ConsumerTurnPort, AsyncWebsocketConsumer):
    """
    WebSocket consumer for handling LiveView connections.

    This consumer handles:
    - Initial connection and session setup
    - Event dispatching from client
    - Sending DOM patches to client
    - Session state management
    - File uploads via binary WebSocket frames
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.view_instance: Optional[Any] = None
        self.session_id: Optional[str] = None
        self._view_group: Optional[str] = None
        self._presence_group: Optional[str] = None
        # Every presence group joined; a mount_batch can join several (#3202).
        self._presence_groups: set = set()
        # The presence-scope group of the view's presence key (#3095).
        self._presence_scope_group: Optional[str] = None
        self._tick_task = None
        # Hot View Replacement (v0.6.1): per-consumer dedup + version
        # counter. ``_hvr_last_reload_id`` drops duplicate broadcasts
        # within a rapid-save burst; ``_hvr_version`` increments on each
        # applied class swap and is echoed to the client for telemetry.
        self._hvr_version: int = 0
        self._hvr_last_reload_id: Optional[str] = None
        # The digest of the parameter-contract manifest this connection last
        # sent in full; an unchanged one is sent as its digest (#4307).
        self._parameter_contract_sent: Optional[str] = None
        # Consumer-owned monotonic VDOM wire version (#1788). This is the
        # SINGLE SOURCE OF TRUTH for the ``version`` field on every
        # client-checked outbound frame (patch / html_update / mount /
        # html_recovery). It is decoupled from the Rust view's internal
        # ``self.version`` (which ``_rust_view.reset()`` restarts at 0 on
        # baseline loss — e.g. a contract-discovery failure or a background
        # render's discarded baseline; the patch-compression fallback keeps
        # its baseline since #4229). Stamping the consumer
        # counter keeps the wire sequence strictly monotonic per-CONNECTION,
        # so a post-baseline-loss ``html_update`` still satisfies the client's
        # ``clientVdomVersion === data.version - 1`` check
        # (``static/djust/src/02-response-handler.js:58``) and the client
        # accepts it directly without a ``request_html`` recovery round-trip.
        # SEPARATE from ``_hvr_version`` above (telemetry for ``hvr-applied``).
        self._last_sent_version: int = 0
        # Sticky LiveViews (Phase B): per-connection stash of preserved
        # sticky children staged in handle_live_redirect_mount BEFORE the
        # old view is torn down. Re-registered on the new parent after
        # its mount completes.
        self._sticky_preserved: Dict[str, Any] = {}
        # The other views on this socket (#3252): every view a ``mount`` frame
        # with a ``target_id`` or a ``mount_batch`` entry mounted, keyed by that
        # ``target_id``, each a full root view with its own runtime and
        # per-view state (see ``_view_slots``). The attributes above and
        # ``view_instance`` describe the page view, mounted without one.
        self._slots: Dict[str, "ViewSlot"] = {}
        # Sticky auto-detect (ADR-014): IDs that ``{% live_render sticky=True %}``
        # already re-registered onto the new parent during template render.
        # The post-render slot-scan reads this set and skips the second
        # ``_register_child`` call (which would ``ValueError``) while still
        # including the ID in the ``sticky_hold`` survivor list. Reset at
        # every ``_mount_page`` and ``handle_live_redirect_mount`` entry.
        self._sticky_auto_reattached: set[str] = set()
        # Render lock: serializes tick and event render operations so they
        # cannot concurrently access view_instance state or increment the
        # VDOM version. This prevents the version mismatch race in #560.
        self._render_lock = asyncio.Lock()
        # Track whether a user event is currently being processed so ticks
        # can yield priority to user interactions.
        self._processing_user_event = False
        # The view whose presence turn was last authorized, and when
        # (monotonic), or None: presence frames re-authorize at most every
        # ``PRESENCE_AUTH_INTERVAL_S`` (``_authorize_presence_turn``). Keyed by
        # the view, so a view mounted later never inherits the window.
        self._presence_authorized_at: Optional[Tuple[Any, float]] = None
        # Set once Channels dispatches ``websocket.disconnect`` to us. The
        # ``__call__`` backstop (#3000) runs ``disconnect()`` itself only when
        # the dispatch loop died before that happened.
        self._disconnect_dispatched = False
        # server_push turns that found the session busy, replayed in order once
        # the render lock frees (#3001). See ``_defer_server_push``.
        self._deferred_pushes: Deque[Tuple[Any, Dict[str, Any]]] = collections.deque(
            maxlen=_MAX_DEFERRED_PUSHES
        )
        self._push_drain_task: Optional["asyncio.Task[None]"] = None
        # The queue the page view's frames run on while the socket hosts views
        # beside it (``_view_lanes``, #3252); None until a frame is queued.
        self._lane: Optional["ViewLane"] = None
        # Uploads whose register waits on a view's lane (ref -> the view's
        # consumer), and uploads stopped because a busy view had no room for
        # more of them (#3252).
        self._pending_uploads: Dict[str, Any] = {}
        self._aborted_uploads: Dict[str, Any] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Run the consumer; guarantee ``disconnect()`` cleanup (#3000).

        Channels dispatches messages one at a time from a single loop. If a
        handler raises, the exception leaves that loop, so a queued
        ``websocket.disconnect`` is never dispatched and ``disconnect()``
        never runs: presence, channel groups and the tick task all outlive
        the socket. uvicorn swallows its own ``ClientDisconnected`` here
        without logging, which is how such sessions went unnoticed. When the
        loop dies before the disconnect was dispatched, run the cleanup now,
        then re-raise so the server still sees the failure. Cancellation
        (server shutdown) is not intercepted.

        With ``LIVEVIEW_CONFIG["worker_threads"]`` on (#3074), the session is
        pinned to one thread of the worker pool for its lifetime: every
        thread-sensitive ``sync_to_async`` this consumer (and every task it
        spawns) makes runs on that thread. See ``djust.worker_pool``.
        """
        from .worker_pool import bind_session

        binding = bind_session()
        try:
            await super().__call__(scope, receive, send)
        except Exception:
            if not getattr(self, "_disconnect_dispatched", False):
                self._disconnect_dispatched = True
                try:
                    await self.disconnect(1011)
                except Exception as exc:  # noqa: BLE001 — cleanup must not mask the cause
                    # disconnect() runs application cleanup hooks (ADR-038).
                    self._log_view_hook_failure(
                        getattr(self, "view_instance", None),
                        exc,
                        "disconnect() cleanup after a failed dispatch loop raised",
                        traceback=True,
                    )
            raise
        finally:
            # The consumer is going away (a cancellation does not run
            # ``disconnect``): no view's queued turn outlives it (#3252).
            self._cancel_lanes()
            if binding is not None:
                binding.release()

    async def dispatch(self, message: Dict[str, Any]) -> None:
        """Channels' dispatch, minus one hop for ``server_push`` and
        ``db_notify`` with the pool on.

        Channels runs ``aclose_old_connections()``, a ``sync_to_async`` hop,
        before EVERY message. With the worker pool on (#3074) a
        ``server_push`` or (#4166) ``db_notify`` message skips that hop here:
        the turn runs Django's ``close_old_connections()`` itself, on the
        session's thread and before any hook can touch the database (inside
        the offloaded turn's single hop, or as the stock turn's first step).
        A push or notification that is skipped (the session's own broadcast,
        a user event in progress, the render lock held) or deferred does no
        DB work, so it needs no check. Every other message, and every message with the
        pool off, goes through Channels unchanged.
        """
        msg_type = message.get("type")
        if msg_type in ("server_push", "db_notify"):
            from .worker_pool import offload_enabled

            if offload_enabled():
                if msg_type == "server_push":
                    await self.server_push(message)
                else:
                    await self.db_notify(message)
                return
        elif msg_type == "websocket.receive":
            # Pool on (#3095): the connection check is deferred to the
            # session's thread, which runs it before its next task, instead
            # of costing an event-loop hop per frame.
            from .worker_pool import mark_db_check_due

            if mark_db_check_due():
                await self.websocket_receive(message)
                return
        await super().dispatch(message)

    async def websocket_disconnect(self, message: Dict[str, Any]) -> None:
        """Record that the disconnect reached us, then run Channels' handler."""
        self._disconnect_dispatched = True
        try:
            await super().websocket_disconnect(message)
        except Exception:
            # Channels' handler can fail before it calls disconnect() (a
            # group_discard error). Let the __call__ backstop run the cleanup
            # then; never run a disconnect() that already started twice.
            if not getattr(self, "_disconnect_entered", False):
                self._disconnect_dispatched = False
            raise

    def _origin_token(self) -> Optional[str]:
        """What a push sent from one of this socket's handlers is tagged with (#1677).

        The channel name for the page view. A view mounted beside it adds its
        ``target_id``, so a push from a handler of one view to another view
        of the same socket is delivered, and only a view's push to itself is
        skipped as its own self-broadcast.
        """
        name = getattr(self, "channel_name", None)
        target = getattr(self, "target_id", None)
        return f"{name}|{target}" if name and target else name

    # ------------------------------------------------------------------ #
    # #3658 (TC9): one ``render`` frame per turn result. The view's queued
    # effects (push events, flash, page metadata, layout, navigation) ride in
    # its ``effects`` list, drained once in the canonical order
    # (``djust._render_frame``). After the frame the ``defer()`` callbacks
    # run; whatever they queued goes out in one effects-only frame
    # (``source: "deferred"``).
    # ------------------------------------------------------------------ #

    async def _send_render(self, frame: Dict[str, Any], *views: Any, finish: bool = True) -> None:
        """Send ``frame`` as a ``render`` frame carrying the queued effects.

        ``frame`` holds the frame's fields (a legacy ``type`` key, if any, is
        dropped). ``views`` are drained root first (default: the page view).
        ``finish`` runs the ``defer()`` callbacks and sends their effects.
        """
        from ._render_frame import adrain_effects, raise_collected, render_frame

        fields = {k: v for k, v in frame.items() if k not in ("type", "effects")}
        errors: List[BaseException] = []
        effects = list(frame.get("effects") or []) + await adrain_effects(
            *(views if views else (self.view_instance,)), errors=errors
        )
        await self.send_json(render_frame(effects=effects, **fields))
        # A layout that failed under DEBUG is re-raised once the frame (its
        # DOM part and the other effects) has gone out.
        raise_collected(errors)
        if finish:
            await self._finish_turn_effects()

    async def _send_effects(
        self,
        source: str,
        *views: Any,
        kinds: Optional[Tuple[str, ...]] = None,
    ) -> bool:
        """Send the queued effects in one effects-only ``render`` frame.

        Nothing is sent when nothing is queued. ``views`` default to the page
        view; ``kinds`` limits the drain (``flush_push_events()`` sends only
        ``push_event``). Returns whether a frame was sent.
        """
        from ._render_frame import adrain_effects, raise_collected, render_frame

        errors: List[BaseException] = []
        effects = await adrain_effects(
            *(views if views else (self.view_instance,)), kinds=kinds, errors=errors
        )
        if effects:
            await self.send_json(render_frame(source=source, effects=effects))
        raise_collected(errors)
        return bool(effects)

    async def _finish_turn_effects(self) -> None:
        """Run the ``defer()`` callbacks, then send what they queued (§2.4)."""
        await self._flush_deferred()
        await self._send_effects("deferred")

    async def _flush_deferred(self) -> None:
        """Drain and execute callbacks queued via :meth:`LiveView.defer`.

        Wire-in pattern: this method is called from two locations —
        (a) inside :meth:`_send_update` itself (alongside the other
        ``_flush_*`` methods), and (b) at every per-handler post-render
        site that already calls ``_flush_pending_layout`` (10 sites).
        The (b) sites are technically redundant when (a) preceded — the
        drain is idempotent on an empty queue — but they preserve
        symmetry with the existing ``_flush_*`` family which has the same
        redundancy. Removing only ``_flush_deferred``'s (b) wiring would
        create asymmetry that future contributors would re-introduce.
        See post-merge follow-up Action #163 for a milestone-level
        cleanup that drops all redundant ``_flush_*`` calls together.

        Runs **after** every other post-render flush (push events, flash,
        page metadata, layout) so deferred callbacks observe the
        post-patch state. Phoenix-style ``send(self(), :foo)`` semantics —
        useful for telemetry, post-render cleanup, or follow-up side
        effects that should fire after the user sees the change.

        Each callback is invoked in a try/except. Sync callbacks run
        directly; async callbacks (``async def`` or coroutine-returning)
        are awaited inline. A failing deferred callback logs at WARN with
        full traceback and continues to the next — a deferred callback's
        failure must not break the WebSocket connection or the user's
        interactive flow.

        Does NOT trigger a re-render after callbacks complete; if a
        callback needs to re-render, the caller should use
        :meth:`AsyncWorkMixin.start_async` instead.
        """
        if not self.view_instance:
            return
        if not hasattr(self.view_instance, "_drain_deferred"):
            return
        callbacks = self.view_instance._drain_deferred()
        # Defensive: same shape as ``_flush_flash`` — guard against test
        # mocks (a ``Mock`` ``view_instance`` returns a ``Mock``, not a
        # list) and any legacy view that overrode ``_drain_deferred`` to
        # return non-list.
        if not isinstance(callbacks, list) or not callbacks:
            return
        for callback, args, kwargs in callbacks:
            try:
                result = callback(*args, **kwargs)
                # Async callbacks: await inline. Mirrors the inspect-based
                # detection used elsewhere (e.g. async event handlers).
                if inspect.iscoroutine(result):
                    await result
            except Exception as exc:
                view = self.view_instance
                self._log_view_hook_failure(
                    view,
                    exc,
                    "[djust] Deferred callback %s on %s raised; continuing to next",
                    getattr(callback, "__qualname__", repr(callback)),
                    view.__class__.__name__,
                    level="warning",
                    traceback=True,
                )

    async def _send_noop(
        self,
        async_batch: Optional[str] = None,
        ref: Optional[int] = None,
        snapshot_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Send a lightweight noop acknowledgment to the client.

        Tells the client the event was processed but no DOM update is needed.
        The client clears loading state (spinners, disabled buttons) without
        touching the DOM.

        Args:
            async_batch: The token of the background batch this turn started.
                Sends ``async_pending`` with it, so the client keeps its loading
                state until that batch's ``async_complete`` (#4309).
            ref: Event reference number echoed back from the client's request (#560).
            snapshot_fields: Session-bound snapshot refresh after a committed turn.
        """
        msg: Dict[str, Any] = {}
        if async_batch:
            msg["async_pending"] = True
            msg["async_batch"] = async_batch
        if ref is not None:
            msg["ref"] = ref
        msg.update(snapshot_fields or {})
        # One frame: the acknowledgement and the turn's effects (#3658).
        await self._send_render(msg)

    async def _send_child_update(
        self,
        view_id: str,
        patches: list,
        version: int,
    ) -> None:
        """Send a VDOM patch frame targeted at a specific child view.

        Phase A of Sticky LiveViews introduces the ``child_update`` wire
        frame: the client's ``45-child-view.js`` module scopes the patches
        to the child's subtree (selector
        ``[dj-view][data-djust-embedded="..."]``) so patch coordinates
        don't collide with the parent view's VDOM.

        Phase B added the sibling ``sticky_update`` frame for sticky
        preservation across live_redirect (see :meth:`_send_sticky_update`).

        Args:
            view_id: The child's ``view_id`` as assigned by
                ``StickyChildRegistry._assign_view_id``.
            patches: VDOM patch list, same shape as ``html_update``.
            version: Child-local VDOM version number.
        """
        await self.send_json(
            {
                "type": "child_update",
                "view_id": view_id,
                "patches": patches,
                "version": version,
            }
        )

    async def _send_sticky_update(
        self,
        view_id: str,
        patches: list,
        version: int,
    ) -> None:
        """Send a VDOM patch frame targeted at a preserved sticky child.

        Phase B of Sticky LiveViews. ``sticky_update`` is the sibling of
        ``child_update`` (Phase A) — same ``{view_id, patches, version}``
        shape, but the client scopes the patches to the sticky subtree
        (``[dj-sticky-view="<id>"]``) via the new
        ``applyPatches(patches, rootEl)`` variant rather than the parent
        view's root. This lets the sticky child re-render without
        colliding with the parent's VDOM coordinates.

        Args:
            view_id: The sticky child's ``sticky_id`` (also its
                ``view_id`` on the parent registry).
            patches: VDOM patch list, same shape as ``html_update``.
            version: Per-child VDOM version number; tracked on the client
                via ``clientVdomVersions: Map<view_id, number>``.
        """
        await self.send_json(
            {
                "type": "sticky_update",
                "view_id": view_id,
                "patches": patches,
                "version": version,
            }
        )

    async def _flush_all_pending(self, source: str = "deferred") -> None:
        """End a turn that sent no ``render`` frame of its own.

        Sends the page view's queued effects (if any) as one effects-only
        frame tagged ``source``, then runs the ``defer()`` callbacks and sends
        their effects. After a ``render`` frame this is a no-op unless
        something queued more in between: every turn-end path calls it, so no
        path can drop a queued command (#1643).
        """
        await self._send_effects(source)
        await self._finish_turn_effects()

    async def send_error(self, error: str, **context: Any) -> None:
        """
        Send an error response to the client with consistent formatting.
        Also emits the liveview_server_error signal for monitor integrations.

        In DEBUG mode, includes additional fields for developer diagnostics:
        - ``debug_detail``: unsanitized error message
        - ``traceback``: abbreviated traceback (last 3 frames)
        - ``hint``: actionable suggestion when available
        """
        from .security.error_handling import build_error_frame

        response = build_error_frame(error, **context)
        await self.send_json(response)
        _emit_liveview_server_error(getattr(self, "view_instance", None), error, context)

    async def _dispatch_async_work(self, event_name: Any = _CURRENT_EVENT) -> None:
        """
        Check if the handler scheduled background work via start_async().

        ``event_name`` labels the result frames so the client clears the
        right loading state. It defaults to the current user event; the
        server-originated turns (tick, server_push, db_notify) pass ``None``,
        since no client loading state belongs to them (#2955).

        If _async_tasks is set, spawn each callback as an asyncio task
        so they run after the current response is sent to the client.
        When each callback completes, re-render and send updated patches.
        """
        if not self.view_instance:
            return

        from .mixins.async_work import track_async_task, track_running_async_task

        if event_name is _CURRENT_EVENT:
            event_name = getattr(self, "_current_event_name", None)

        # Explicit child work a server-originated turn's hook queued (tick,
        # server_push, db_notify) runs under each child's owned, authorized
        # path, as the runtime does after its own turns (ADR-038 E3-3).
        runtime = getattr(self, "_runtime", None)
        if runtime is not None and runtime.view_instance is self.view_instance:
            runtime._dispatch_explicit_child_queues(event_name)

        tasks = getattr(self.view_instance, "_async_tasks", None)
        if tasks:
            # Spawn all pending tasks. Each is recorded as running until it
            # finishes, so cancel_async_all() can mark it cancelled (#2969).
            for task_name, (callback, args, kwargs) in list(tasks.items()):
                future = asyncio.ensure_future(
                    self._run_async_work(task_name, callback, args, kwargs, event_name=event_name)
                )
                track_async_task(self.view_instance, future, callback)
                track_running_async_task(self.view_instance, task_name, future)
            # Clear all scheduled tasks
            self.view_instance._async_tasks = {}

    async def _run_async_work(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        """Run a start_async callback as an ``async``/``start`` turn (ADR-044).

        The turn chain runs before the callback starts; the result is handled
        in a nested ``async``/``result`` turn under the render lock. See
        :meth:`_run_async_work_body`.
        """
        await self._async_start_turn(
            self.view_instance, task_name, callback, args, kwargs, event_name
        )

    @_consumer_turn("async", "start", locked=False)
    async def _async_start_turn(
        self,
        view: Any,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        await self._run_async_work_body(task_name, callback, args, kwargs, event_name)

    @_consumer_turn("async", "result")
    async def _async_result_turn(
        self, view: Any, task_name: str, complete: Callable[[], Awaitable[None]]
    ) -> None:
        """Handle a background result as an ``async``/``result`` turn (lock held)."""
        await complete()

    async def _run_async_work_body(
        self,
        task_name: str,
        callback: Callable[..., Any],
        args: Any,
        kwargs: Any,
        event_name: Optional[str] = None,
    ) -> None:
        """
        Execute a start_async callback in a thread, then re-render the view.

        This runs after the initial response has been sent (with loading state).
        When the callback completes, render_with_diff is called and the result
        is sent to the client, completing the loading cycle.

        Updates are tagged with ``source="async"`` so the client can buffer
        them during pending user event round-trips (event sequencing #560).

        If the task was cancelled via cancel_async(), the re-render is skipped.

        Args:
            task_name: Name of the task being executed (for tracking/cancellation).
            callback: The callback function to execute.
            args: Positional arguments for the callback.
            kwargs: Keyword arguments for the callback.
            event_name: The event that triggered this async work. Included in
                the response so the client can clear the correct loading state.
        """
        # Bind the mounted view to a non-None local. Background work runs after
        # mount; if the view was torn down (view_instance nulled) there is nothing
        # to re-render — return early (behavior-equivalent to the existing
        # hasattr(None, ...) == False short-circuits, and the unguarded
        # render_with_diff below would otherwise require a non-None view).
        view = self.view_instance
        if view is None:
            return

        # Check if task was cancelled before starting
        if hasattr(view, "_async_cancelled"):
            if task_name in view._async_cancelled:
                view._async_cancelled.discard(task_name)
                logger.debug("Async task %s was cancelled, skipping execution", task_name)
                await self._settle_cancelled_async(view, event_name)
                return

        # The callback starts only under current authority. Under the render
        # lock: the check stashes, then pops, the view's authorized request,
        # which a lock-holding turn may be relying on.
        async with self._render_lock:
            if self.view_instance is not view:
                return
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
            finally:
                self._end_explicit_turn(view)
            # cancel_async() may have arrived while this waited for the
            # lock: the callback must not start then either (#2969).
            cancelled = getattr(view, "_async_cancelled", None)
            cancelled_now = cancelled is not None and task_name in cancelled
            if cancelled_now and cancelled is not None:
                cancelled.discard(task_name)
        if cancelled_now:
            logger.debug("Async task %s was cancelled, skipping execution", task_name)
            await self._settle_cancelled_async(view, event_name)
            return

        result = None
        error = None

        try:
            # Dispatch through the ONE shared helper so the sync/async handling
            # can never drift from the runtime twin (#2020, #2016 / #1646). It
            # awaits an async callback directly and thread-dispatches a sync one
            # (with the legacy coroutine-return unwrap for pre-v0.4.2 callbacks).
            from .mixins.async_work import run_async_callback

            result = await run_async_callback(callback, args, kwargs, owner=view)

            # Teardown identity-guard (#1940, #245/#1198 commit-or-rollback /
            # identity-guard class). The callback above is the FIRST await in
            # this detached ``ensure_future`` task; during that await window
            # ``disconnect`` (-> ``view_instance = None``) and
            # ``handle_live_redirect_mount`` / a re-mount (-> ``view_instance``
            # reassigned to a NEW view) can run. ``view`` was captured BEFORE the
            # await (line ~1122), so once control returns here the mount this
            # task was rendering for may be gone or replaced. Re-validate that the
            # consumer's LIVE view is still the captured one before any state
            # mutation (``handle_async_result``) or render-send. If it changed,
            # drop the completed work's re-render — every alternative is wrong:
            # origin/main re-read ``self.view_instance`` LIVE (AttributeError on
            # disconnect, or NEW-view contamination on re-mount); capturing and
            # blindly writing the OLD view contaminates a torn-down/replaced view
            # (#1939). The only correct action post-teardown is to stop. Cheap
            # identity check; no new consumer state. NOTE: cancellation mid-thread
            # cannot stop the worker (``sync_to_async`` runs in a thread pool), so
            # an identity-guard here — not task cancellation — is the right cure.
            if self.view_instance is not view:
                logger.debug(
                    "Async task %s completed after view teardown/re-mount; "
                    "dropping stale re-render",
                    task_name,
                )
                return

            # Check if task was cancelled during execution
            if hasattr(view, "_async_cancelled"):
                if task_name in view._async_cancelled:
                    view._async_cancelled.discard(task_name)
                    logger.debug("Async task %s was cancelled, skipping re-render", task_name)
                    await self._settle_cancelled_async(view, event_name)
                    return

            # Serialise on the SAME lock server_push / db_notify / _tick_once
            # use, and for the same reason: the render helper documents that its
            # caller must already hold it, and the PyO3 view's VDOM baseline is
            # not thread-safe (#2830).
            #
            # Unlike those paths this one WAITS rather than taking a bounded
            # wait and skipping: a skipped async render is an async result the
            # client never receives, whereas a delayed one still lands.
            async with self._render_lock:

                async def complete() -> None:
                    if self.view_instance is not view:
                        return
                    if not await self._authorize_explicit_consumer_turn(view):
                        return
                    # Call handle_async_result if defined (success path) — INSIDE
                    # the lock (#2840): a handler that mutates view state (the
                    # documented pattern — set ``self.result`` / ``self.error`` so
                    # the re-render displays it) must not interleave with a
                    # concurrent lock-holding render of the same view. The extra
                    # lock hold-time matches what ``_flush_all_pending`` below
                    # already contributes (user deferred callbacks run inline
                    # under the lock); the documented "an async render must not
                    # be slow" trade covers the handler too. Ordering: the
                    # handler still runs BEFORE the identity re-check below
                    # (mirrors the error arm), so a view torn down mid-handler
                    # still gets its user callback — only the stale re-render is
                    # dropped.
                    if hasattr(view, "handle_async_result"):
                        await call_async_result(
                            view, view.handle_async_result, task_name, result=result, error=None
                        )

                    # Identity re-check INSIDE the lock (#1940): the guard above ran
                    # before the unbounded handler + render wait, during which the
                    # view can be torn down or replaced. Rendering the stale view
                    # would bump the connection-wide version and overwrite
                    # _recovery_html with old-view HTML. (The wait's cost to the
                    # tick / broadcast paths is documented on the error arm below.)
                    if self.view_instance is not view:
                        return
                    # Re-render and send patches (mirrors the server_push path).
                    # A result that changed nothing renders and sends nothing
                    # (#4123); its pending work is still flushed.
                    rendered = await self._render_background(view, skip_unchanged=True)
                    if rendered is None:
                        return
                    if rendered.unchanged:
                        await self._flush_all_pending("async")
                        return
                    html, patches = rendered.html, rendered.patches

                    if patches is not None:
                        patch_list = fast_json_loads(patches) if patches else []
                        # Refresh the recovery baseline so a later request_html (e.g.
                        # an async-triggered patch that fails on the client) has fresh
                        # HTML to serve. Mirrors ``dispatch_event`` and server_push (#1202).
                        # Without this, an html_recovery that already consumed
                        # _recovery_html leaves it None, the next request_html returns
                        # "Recovery HTML unavailable", and the client freezes at the
                        # transitional state even though the backend advanced (#1636).
                        # Stamp the consumer-owned wire version (#1788), discarding the
                        # Rust ``version`` for the wire, AND arm recovery in one step so
                        # _recovery_version == this frame's version (#1817).
                        version = self._next_version_armed(html)
                        await self._send_update(
                            patches=patch_list,
                            version=version,
                            event_name=event_name,
                            source="async",
                            **rendered.send_fields,
                        )
                    else:
                        # Full HTML fallback
                        # The fallback sends the full render to the client, so the
                        # recovery baseline must track it too (#1636). Consumer-owned
                        # wire version + recovery arm in one step (#1788, #1817).
                        version = self._next_version_armed(html)
                        await self._send_update(
                            html=rendered.content,
                            version=version,
                            event_name=event_name,
                            source="async",
                            **rendered.send_fields,
                        )

                    await self._flush_all_pending("async")

                await self._async_result_turn(view, task_name, complete)

        except Exception as e:
            error = e
            self._log_view_hook_failure(
                view,
                e,
                "[djust] Error in start_async callback '%s' on %s",
                task_name,
                view.__class__.__name__ if view else "?",
                traceback=True,
            )

            # Teardown identity-guard on the ERROR path too (#1940). A callback
            # that RAISES jumps straight here, skipping the success-path guard
            # above — but the same await-window teardown applies: the callback's
            # own await(s) (or the ``sync_to_async`` dispatch) can interleave a
            # disconnect / re-mount. The error-state ``handle_async_result`` +
            # re-render below must not write against a torn-down / replaced view.
            if self.view_instance is not view:
                logger.debug(
                    "Async task %s errored after view teardown/re-mount; "
                    "dropping stale error re-render",
                    task_name,
                )
                return

            # Error path: let handle_async_result (if defined) record the error,
            # then re-render. The frame is sent even without a handler: the turn
            # announced ``async_pending`` (#2963), and this frame is what ends
            # the client's loading state. Only when a handler ran may a result
            # that changed nothing skip its render and frame (#4123): the
            # handler had its chance to record the failure, and a work-less
            # page then has nothing new to show.
            try:
                # Re-render to show error state
                # Same lock as the success arm, the event path and the tick
                # path (#2830). This arm does the SAME render +
                # version-allocate + send, so leaving it lock-free kept a
                # server-initiated ``source="async"`` frame — the #2829
                # enabler — racing an event-path render. Reachable whenever a
                # callback raises.
                #
                # #2840: the handler await sits INSIDE the lock too (both
                # arms) — its error-state mutation must not interleave with
                # a concurrent lock-holding render. Ordering is preserved
                # (handler → identity re-check → re-render): the re-check
                # deliberately runs AFTER the handler so a view torn down
                # mid-handler still gets its user error callback — only the
                # stale re-render is dropped.
                #
                # Cost, recorded because it is a deliberate trade: this WAITS
                # unboundedly, so a slow render holds the lock while the tick
                # and broadcast paths — bounded 0.1s wait, SKIP on timeout —
                # drop their renders for that window (a stateful tick handler
                # loses the work, not just latency). That matches the
                # documented contention philosophy (db_notify's note), but it
                # is why an async render must not be slow.
                async with self._render_lock:

                    async def complete_error() -> None:
                        if self.view_instance is not view:
                            return
                        if not await self._authorize_explicit_consumer_turn(view):
                            return
                        if hasattr(view, "handle_async_result"):
                            await call_async_result(
                                view, view.handle_async_result, task_name, result=None, error=error
                            )

                        # Identity re-check INSIDE the lock: the guard above ran
                        # before an UNBOUNDED wait (now handler + render), during
                        # which the view can be torn down or replaced (#1940).
                        # Rendering the stale view would bump the
                        # connection-wide version and overwrite _recovery_html
                        # with old-view HTML.
                        if self.view_instance is not view:
                            return
                        await self._send_async_render(
                            view,
                            event_name,
                            skip_unchanged=hasattr(view, "handle_async_result"),
                        )

                    await self._async_result_turn(view, task_name, complete_error)

            except Exception as exc:
                self._log_view_hook_failure(
                    view,
                    exc,
                    "[djust] Error in handle_async_result for task '%s'",
                    task_name,
                    traceback=True,
                )

    async def _send_async_render(
        self, view: Any, event_name: Optional[str], *, skip_unchanged: bool = False
    ) -> None:
        """Render ``view`` and send it as a ``source="async"`` frame.

        The caller holds ``_render_lock``. Shared by the error arm of
        :meth:`_run_async_work` and :meth:`_settle_cancelled_async`. Arms
        recovery so ``_recovery_version`` tracks this frame (#1817).

        ``skip_unchanged`` (#4123): render and send nothing when nothing
        changed since the last render. The error arm passes it only when a
        ``handle_async_result`` ran; the cancelled settle never does, since
        its frame is what ends the event's loading state.
        """
        rendered = await self._render_background(view, skip_unchanged=skip_unchanged)
        if rendered is None or rendered.unchanged:
            return
        html, patches = rendered.html, rendered.patches
        if patches is not None:
            patch_list = fast_json_loads(patches) if patches else []
            await self._send_update(
                patches=patch_list,
                version=self._next_version_armed(html),
                event_name=event_name,
                source="async",
                **rendered.send_fields,
            )
        else:
            await self._send_update(
                html=rendered.content,
                version=self._next_version_armed(html),
                event_name=event_name,
                source="async",
                **rendered.send_fields,
            )

    async def _settle_cancelled_async(self, view: Any, event_name: Optional[str]) -> None:
        """End the loading state a cancelled task's event announced (#2963).

        The event's reply carried ``async_pending: true``, so the client keeps
        the event's loading state until a ``source="async"`` frame naming the
        event arrives. A cancelled task skips its result, so send that frame
        here with the view's current state. Work no event owns
        (``event_name`` None: tick / push / notify turns) announced nothing
        and sends nothing.
        """
        if event_name is None:
            return
        try:
            async with self._render_lock:
                if self.view_instance is not view:
                    return
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                await self._send_async_render(view, event_name)
                await self._flush_all_pending("async")
        except Exception as exc:  # noqa: BLE001 — a settle frame must never raise out of a task
            self._log_view_hook_failure(
                view,
                exc,
                "[djust] Error settling cancelled async task for %s",
                sanitize_for_log(event_name),
                traceback=True,
            )

    def _next_version(self) -> int:
        """Single source of truth for the outbound VDOM wire version (#1788).

        Monotonic per-CONNECTION; decoupled from the Rust view's ``self.version``
        (which ``_rust_view.reset()`` restarts at 0 on baseline loss — e.g. a
        contract-discovery failure; the patch-compression fallback keeps its
        baseline since #4229). Every client-checked frame stamps THIS so the
        wire sequence stays strictly monotonic across a Rust baseline reset, and
        a post-baseline-loss ``html_update`` still satisfies the client's
        ``clientVdomVersion === data.version - 1`` check — no ``request_html``
        recovery round-trip.

        Uses ``getattr`` for the read so consumers built via a partial
        constructor (test fakes that override ``__init__``, or any edge path
        that bypasses the base ``__init__``) still get a valid monotonic
        sequence starting at 1.
        """
        self._last_sent_version = getattr(self, "_last_sent_version", 0) + 1
        return self._last_sent_version

    def _arm_recovery(self, html: str) -> None:
        """Arm the on-demand VDOM recovery baseline.

        Single source of truth for the ``request_html`` recovery state
        (``_recovery_html`` / ``_recovery_version``). Every render-send path —
        ``dispatch_event``, ``server_push``, ``_run_async_work`` — calls this after
        rendering so the baseline can never drift between paths. Hand-copying the
        two-line assignment is exactly how the async path was missed in #1639;
        centralizing it here (#1645) makes a new send path inherit correct arming
        by calling one method. The one-time clear (``_recovery_html = None`` in
        ``handle_request_html``) is the only other writer.

        The recovery version is the consumer's CURRENT ``_last_sent_version``
        (#1788) — NOT a Rust version. Recovery (``html_recovery``) sets
        ``clientVdomVersion = data.version`` directly on the client
        (``static/djust/src/03-websocket.js:727``), so the recovery frame MUST
        carry the consumer version of the frame it replaces. The canonical call
        ordering at every arming site is therefore: allocate ``v`` from
        ``_next_version()`` FIRST, THEN arm recovery (which captures
        ``_last_sent_version == v``), THEN send the frame with ``version=v``.
        """
        # Optional: cleared to None on one-time use (the recovery clear at the
        # request_html path), so the attribute is str | None across its lifetime.
        self._recovery_html: Optional[str] = html
        self._recovery_version = getattr(self, "_last_sent_version", 0)
        self._recovery_contracts: Optional[bytes] = None
        view = getattr(self, "view_instance", None)
        # An event turn that sent patches only left the page unserialized
        # (``html == ""``): recovery serializes the tree committed at this
        # Rust version, if the view is still there (``_deferred_html``).
        from ._deferred_html import deferred_version

        self._recovery_deferred: Optional[int] = (
            deferred_version(view) if not html and view is not None else None
        )
        try:
            self._recovery_owner = weakref.ref(view) if view is not None else None
        except TypeError:
            # Partial consumer test doubles can use non-weakrefable owners.
            self._recovery_owner = None

    def _capture_recovery_contracts(self, frame: Dict[str, Any]) -> None:
        """Detach metadata from the exact parent render frame armed for recovery."""
        if (
            frame.get("type") == "render"
            and frame.get("view_id") is None
            and frame.get("version") == getattr(self, "_recovery_version", None)
            and "parameter_contracts" in frame
        ):
            # Held for the life of the connection, once per view: a
            # deduplicated manifest (wire v2, #4307), compressed (#4189); it
            # is inflated only on the rare html_recovery request.
            self._recovery_contracts = zlib.compress(
                json.dumps(
                    {
                        "parameter_contracts": frame["parameter_contracts"],
                        "parameter_contract_view": frame["parameter_contract_view"],
                    }
                ).encode("utf-8"),
                6,
            )

    def _next_version_armed(self, html: str) -> int:
        """Advance the wire version AND refresh the recovery baseline in one step.

        This is the canonical primitive for every RENDER-SEND path — any frame
        that ships a freshly-rendered patch/HTML the client applies as new
        display state (and that WRITES ``clientVdomVersion = data.version``,
        ``static/djust/src/02-response-handler.js:77``). It folds the
        ``_next_version()`` allocation and the ``_arm_recovery(html)`` capture
        into a single call so the two can never drift apart.

        Why this exists (#1817): before #1816 (#1788) several render-send paths —
        the async-result error arms, the deferred-activity render, the hotreload
        frame, the time-travel jumps, and the tick / db_notify broadcasts —
        advanced ``_next_version()`` WITHOUT arming recovery. After such a frame
        the client's applied version was ahead of ``_recovery_version``, so a
        later ``request_html`` returned an ``html_recovery`` stamped with the
        STALE ``_recovery_version`` (``handle_request_html`` uses
        ``self._recovery_version`` for the wire). The client then reset
        ``clientVdomVersion`` backwards (``03-websocket.js:727``) and the NEXT
        successful diff's ``data.version - 1`` no longer matched — forcing an
        extra recovery round-trip. Routing every render-send path through this
        helper keeps ``_recovery_version == _last_sent_version`` after each
        applied frame, so recovery always resets the client to the version it is
        actually on (#1646 parallel-path discipline: one helper, not N hand-copied
        two-line pairs).

        ``html`` MUST be the full PRE-STRIP HTML returned by
        ``render_with_diff()`` (before ``_strip_comments_and_whitespace`` /
        ``_extract_liveview_content``) — ``handle_request_html`` strips and
        extracts the cached ``_recovery_html`` on demand, so arming with the
        already-stripped/extracted content would double-process it.

        NON-render frames (the mount baseline, ``navigate`` / ``reload`` /
        error-only frames with no new render HTML) must stay on the bare
        ``_next_version()`` — they advance the wire sequence but have no
        client-applied display HTML to recover to.
        """
        version = self._next_version()
        self._arm_recovery(html)
        return version

    @staticmethod
    def _hotreload_broadcast_suppressed(patches: Optional[list]) -> bool:
        """Should this hot-reload broadcast be dropped? (#763, #2215)

        The suppression this answers used to live inside `_send_update`, and
        that was the bug: Python evaluates arguments before the call, so the
        armed `version=self._next_version_armed(html)` kwarg was already spent
        by the time the guard ran, and the version went to a frame that never
        left. Asking HERE — at the one `hotreload=True` call site, before
        allocating — is the whole fix.

        It is the ONLY place the question is asked; the guard inside
        `_send_update` is deliberately gone rather than kept as a backstop, so
        the two cannot drift and there is no second, silent way to fail
        (#1646, #2233). The comment where it used to be explains why that
        direction is the safe one.
        """
        return patches == []

    async def _send_update(
        self,
        patches: Optional[list] = None,
        html: Optional[str] = None,
        version: int = 0,
        cache_request_id: Optional[str] = None,
        reset_form: bool = False,
        timing: Optional[Dict[str, Any]] = None,
        performance: Optional[Dict[str, Any]] = None,
        hotreload: bool = False,
        file_path: Optional[str] = None,
        event_name: Optional[str] = None,
        broadcast: bool = False,
        async_batch: Optional[str] = None,
        source: Optional[str] = None,
        ref: Optional[int] = None,
        parameter_contract_snapshot: Optional[Dict[str, Any]] = None,
        snapshot_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Send a patch or full HTML update to the client.

        Handles both JSON and binary (MessagePack) modes, building the response
        with all optional fields.

        Args:
            patches: VDOM patches to apply (if available, can be empty list)
            html: Full HTML content (fallback when patches is None)
            version: VDOM version for client sync
            cache_request_id: Optional ID for client-side caching (@cache decorator)
            reset_form: Whether to reset form state after update
            timing: Basic timing data for backward compatibility
            performance: Comprehensive performance data
            hotreload: Whether this is a hot reload update
            file_path: File path that triggered hot reload (if hotreload=True)
            event_name: Name of the event that triggered this update (for debug payload)
            async_batch: The token of the background batch this turn started;
                sent with ``async_pending`` (#4309).
            source: Update source tag for client-side event sequencing (#560).
                Values: "tick" (periodic ticks), "broadcast" (server_push),
                "async" (start_async completions), "event" (user-initiated).
                The client buffers tick/broadcast/async patches during pending
                user event round-trips to prevent version interleaving.
            ref: Event reference number echoed back from the client's request,
                allowing the client to match responses to sent events (#560).
            parameter_contract_snapshot: Public contract fields captured with this
                render. Forces a JSON envelope and caches the fields with the
                matching recovery baseline; never rebuild these from current state.
        """
        # #763's empty-patch hot-reload suppression USED TO LIVE HERE, and it is
        # deliberately gone: it now happens at the one `hotreload=True` call
        # site, before the wire version is allocated. See
        # `_hotreload_broadcast_suppressed`.
        #
        # Deliberate, because the two placements fail differently (#2233 — remove
        # the redundant mechanism rather than test around it). Suppressing HERE
        # cannot prevent the caller from having already evaluated
        # `version=...armed(html)` as an argument, so a caller that gets it
        # wrong spends a version on a frame that never ships — a SILENT client
        # version lag costing a recovery round-trip, which is #2215 and took two
        # years to find. With the check only at the call site, a future
        # `hotreload=True` caller that repeats that mistake instead SENDS an
        # empty-patch frame: wasteful, exactly the #763 noise, and loud — the
        # client's version stays consistent and
        # `test_an_idle_connection_receives_no_unsolicited_frames` sees the
        # frame. Trading a silent correctness bug for a visible performance one
        # is the right direction.
        #
        # NON-hot-reload empty patches are still sent, unchanged: user events
        # that legitimately produce no diff still need an acknowledgment so the
        # client can clear loading state.

        # Note: patches=[] (empty list) is valid and should be sent as "patch" type
        # Only patches=None indicates we should send html_update
        if patches is not None:
            response: Dict[str, Any] = {
                "type": "render",
                "patches": patches,
                "version": version,
            }
            # Include HTML if provided (e.g., patch compression fallback)
            if html:
                response["html"] = html
            # #654: gate timing/performance on DEBUG or DJUST_EXPOSE_TIMING so
            # production clients (including unauthenticated cross-origin
            # observers under CSWSH) don't see server-side code-path timings.
            # The browser debug panel is unaffected — it receives timing via
            # _attach_debug_payload which has its own DEBUG gate.
            if _should_expose_timing():
                if timing:
                    response["timing"] = timing
                if performance:
                    response["performance"] = performance
            if reset_form:
                response["reset_form"] = True
            if cache_request_id:
                response["cache_request_id"] = cache_request_id
            if hotreload:
                response["hotreload"] = True
                if file_path:
                    response["file"] = file_path
            if broadcast:
                response["broadcast"] = True
            if async_batch:
                response["async_pending"] = True
                response["async_batch"] = async_batch
            if event_name:
                response["event_name"] = event_name
            if source:
                response["source"] = source
            if ref is not None:
                response["ref"] = ref
            self._attach_debug_payload(response, event_name, performance)
            if parameter_contract_snapshot is not None:
                response.update(parameter_contract_snapshot)
                self._capture_recovery_contracts(response)
            if snapshot_fields:
                # ADR-038: an explicit root's refreshed signed snapshot.
                response.update(snapshot_fields)
            await self._send_render(response)
        else:
            response = {
                "type": "render",
                "html": html,
                "version": version,
            }
            if reset_form:
                response["reset_form"] = True
            if cache_request_id:
                response["cache_request_id"] = cache_request_id
            if async_batch:
                response["async_pending"] = True
                response["async_batch"] = async_batch
            if event_name:
                response["event_name"] = event_name
            if source:
                response["source"] = source
            if ref is not None:
                response["ref"] = ref
            self._attach_debug_payload(response, event_name)
            if parameter_contract_snapshot is not None:
                response.update(parameter_contract_snapshot)
                self._capture_recovery_contracts(response)
            if snapshot_fields:
                # ADR-038: an explicit root's refreshed signed snapshot.
                response.update(snapshot_fields)
            await self._send_render(response)

    async def _dispatch_released_child_event(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Release an event queued on an embedded child's activity (#4179).

        The root's authority is freshly checked first (a revoked one is denied
        and closed 4403, as for a root event); the child's own checks, handler,
        render and ``embedded_update`` are the runtime's child path. A child no
        longer on the page is dropped without an error frame.
        """
        from .runtime import _still_owned

        root = self.view_instance
        runtime = getattr(self, "_runtime", None)
        if root is None or runtime is None or not _still_owned(root, target_view):
            logger.debug(
                "Released activity event for an embedded view no longer on the page dropped"
            )
            return
        if not await self._authorize_released_explicit_event(root):
            return  # root authority revoked: denied and closed 4403, as for a root event
        try:
            await runtime._dispatch_released_child_event(target_view, event_name, params, event_ref)
        finally:
            self._end_explicit_turn(root)

    async def _authorize_released_explicit_event(self, target_view: Any) -> bool:
        """Freshly authorize an explicit view's queued event released here (ADR-038).

        The runtime authorizes an explicit event before its turn, so its own
        activity drain runs already authorized. This consumer drain is reached
        from ``db_notify`` with no authorized turn, so each released event gets
        the runtime's check — ``authorize_event`` on a fresh request against the
        mount binding — and the runtime's fail-closed outcome. Only the mounted
        root carries that binding, so it is only called with the root: children
        are dispatched through the runtime's child path under the root's fresh
        authority (``_dispatch_released_child_event``, #4179).
        """
        if self.view_instance is None:
            # Already denied (or torn down) earlier in this drain.
            return False
        runtime = getattr(self, "_runtime", None)
        binding = getattr(runtime, "_explicit_mount_binding", None)
        try:
            if runtime is None or binding is None or target_view is not runtime.view_instance:
                raise PermissionError("no mount binding for this target")
            from ._exposure_auth import aauthorize_event

            request = await runtime.transport.explicit_event_request(target_view)
            authorized = await aauthorize_event(target_view, request, binding)
        except Exception:
            # No exception text or traceback: auth providers may include
            # credentials or other internal state in their exceptions.
            revoked = self.view_instance
            if runtime is not None and runtime.view_instance is target_view:
                runtime.view_instance = None
            self.view_instance = None
            await self.send_error(
                "Event authorization failed. Please reload the page.", code="permission_denied"
            )
            await self.close(code=4403)
            await self._release_revoked_view(revoked)
            return False
        target_view._djust_event_request = authorized
        return True

    async def _authorize_explicit_consumer_turn(self, view: Any) -> bool:
        """Fresh authority for a server-originated turn on a root.

        Tick, server_push, db_notify and NOTIFY-drained background work carry
        no inbound event request. Like the runtime's background turns (ADR-038
        D-l), each is authorized against a freshly loaded session before the
        application hook runs; :meth:`_render_background` then commits declared
        state before the frame. A revoked turn gets the foreground denial.
        The caller pops the stashed request with :meth:`_end_explicit_turn`
        when the turn ends.
        """
        runtime = getattr(self, "_runtime", None)
        try:
            if runtime is None:
                raise PermissionError("no runtime owns this view")
            await runtime.authorize_explicit_turn(view)
            return True
        except Exception:  # noqa: BLE001 — auth providers may carry credentials
            await self._deny_explicit_consumer_turn(view)
            return False

    async def _deny_explicit_consumer_turn(self, view: Any) -> None:
        """The foreground denial for a server-originated explicit turn whose
        fresh authorization failed: drop the view, ``permission_denied``, close
        4403, release it. Shared by the stock turn
        (:meth:`_authorize_explicit_consumer_turn`) and the worker-pool push
        turn, which authorizes inside its hop (#4152)."""
        runtime = getattr(self, "_runtime", None)
        if runtime is not None and runtime.view_instance is view:
            runtime.view_instance = None
        revoked = None
        if self.view_instance is view:
            revoked, self.view_instance = view, None
        await self.send_error(
            "Event authorization failed. Please reload the page.", code="permission_denied"
        )
        await self.close(code=4403)
        await self._release_revoked_view(revoked)

    @staticmethod
    async def _release_revoked_view(view: Any) -> None:
        """Tear down a root whose authority was revoked, once its socket is
        closed (#3250 review L1). The view was dropped from the consumer before
        the close, so the disconnect no longer sees it: without this its
        background work, waiters and live handles outlived the connection."""
        if view is None:
            return
        from ._child_lifecycle import arelease_root_view, fire_view_disconnected

        try:
            await fire_view_disconnected(view)
        finally:
            await arelease_root_view(view, navigation=False, reason="view_disconnect")

    @staticmethod
    def _end_explicit_turn(view: Any) -> None:
        """Drop a turn's authorized request so no later turn can reuse it."""
        if view is not None:
            view.__dict__.pop("_djust_event_request", None)

    async def _authorize_presence_turn(self, view: Any) -> bool:
        """Authorize a presence frame's delivery, at most once per interval.

        Presence (cursor) frames can be very frequent, so one authorization
        against the stored session covers this view's presence frames for
        ``PRESENCE_AUTH_INTERVAL_S`` seconds; every other server turn is
        authorized each time. A refusal closes the connection like any other
        (:meth:`_deny_explicit_consumer_turn`) and clears the window. Under the
        render lock, because a refusal releases the view.
        """
        last = self._presence_authorized_at
        if (
            last is not None
            and last[0]() is view
            and 0 <= _presence_clock() - last[1] < PRESENCE_AUTH_INTERVAL_S
        ):
            return True
        async with self._render_lock:
            if self.view_instance is not view:
                return False
            try:
                allowed = await self._authorize_explicit_consumer_turn(view)
            finally:
                self._end_explicit_turn(view)
        self._presence_authorized_at = (weakref.ref(view), _presence_clock()) if allowed else None
        return allowed

    async def _dispatch_single_event(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Replay one deferred ``dj_activity`` event as an ``event``/``deferred`` turn.

        ADR-044: the replay runs a handler, so it runs the turn chain. See
        :meth:`_dispatch_single_event_body` for the dispatch itself.
        """
        if target_view is None:
            return
        turn = Turn(
            "event",
            "ws",
            source="deferred",
            view=target_view,
            event=event_name if isinstance(event_name, str) else None,
            params=params if isinstance(params, dict) else None,
            scope=getattr(self, "scope", None),
            session_id=getattr(self, "session_id", None),
            port=self,
            ref=event_ref,
        )
        turn._locked = True  # the flush runs under the render lock
        from .security.error_handling import event_error_ref

        # #4322: a replay's error frames never carry another event's ref.
        with event_error_ref(None):
            await run_turn(
                turn,
                lambda _turn: self._dispatch_single_event_body(
                    target_view, event_name, params, event_ref
                ),
            )

    async def _dispatch_single_event_body(
        self,
        target_view: Any,
        event_name: str,
        params: Dict[str, Any],
        event_ref: Optional[int] = None,
    ) -> None:
        """Minimal event dispatch used by the activity-deferral flush path.

        Invariants vs ``ViewRuntime.dispatch_event``:

        * The caller MUST already hold ``self._render_lock``. This method
          does NOT acquire or release it — ``asyncio.Lock`` is non-reentrant
          and the flush is driven from inside the main event handler
          which already owns the lock.
        * The activity-gate check is NOT re-run. Events reach this path
          only because the flush already decided they should dispatch;
          re-triggering the gate would re-queue them indefinitely.
        * ``params`` MUST have any ``_activity`` marker stripped by the
          caller.
        * Exceptions from the handler are logged and swallowed so a single
          bad event cannot break the remainder of the flush.

        The method still runs the standard security validation pipeline
        (unsafe name → reject, missing handler → reject, rate limit,
        permission check) so deferred events have the same auth posture
        as live events. After a successful handler call it re-renders
        the view and emits exactly one patch/HTML frame (matching the
        main ``dispatch_event`` output shape), then flushes push events /
        flash / metadata / layout so downstream side-effects reach the
        client in the same round-trip.
        """
        import time

        # ADR-038: events queued on a hidden activity are validated when they
        # are dispatched. That includes fresh authorization, which this drain (run from db_notify, outside any
        # authorized runtime turn) must apply itself.
        root = self.view_instance
        if target_view is not root:
            # #4179: an event queued on an embedded child's activity goes
            # through the runtime's child path under the root's authority.
            await self._dispatch_released_child_event(target_view, event_name, params, event_ref)
            return
        if not await self._authorize_released_explicit_event(target_view):
            return

        # --- security / validation (shared with dispatch_event) -----------
        handler = await _validate_event_security(
            self, event_name, target_view, self._rate_limiter, root_view=self.view_instance
        )
        if handler is None:
            return

        positional_args = (params or {}).pop("_args", []) if isinstance(params, dict) else []
        coerce = get_handler_coerce_setting(handler)
        validation = validate_handler_params(
            handler,
            params or {},
            event_name,
            coerce=coerce,
            positional_args=positional_args,
        )
        if not validation["valid"]:
            logger.warning(
                "Deferred-activity event %r failed param validation: %s",
                sanitize_for_log(event_name or ""),
                validation["error"],
            )
            return
        coerced_params = validation.get("coerced_params", params)
        call_args, call_kwargs = validated_call_arguments(validation)

        # --- handler invocation ----------------------------------------
        pre_assigns = _snapshot_assigns(self.view_instance)
        try:
            await _call_handler(handler, call_kwargs or None, positional_args=call_args)
        except Exception as exc:  # noqa: BLE001 — never break the flush
            self._log_view_hook_failure(
                target_view,
                exc,
                "Deferred-activity event %r on %s raised during dispatch",
                sanitize_for_log(event_name or ""),
                type(target_view).__name__,
                traceback=True,
            )
            return

        # Waiter notification (ADR-002) — same posture as the main path.
        if hasattr(target_view, "_notify_waiters"):
            try:
                target_view._notify_waiters(event_name, coerced_params or {})
            except Exception as exc:  # noqa: BLE001
                self._log_view_hook_failure(
                    target_view,
                    exc,
                    "Waiter notification for deferred %r failed: %s",
                    event_name,
                    exc,
                    level="warning",
                )

        # --- render + emit one update frame ----------------------------
        # Bind the mounted view to a non-None local for the direct-attribute
        # accesses below. The caller (the activity-deferral flush) only reaches
        # this method with a mounted view + held render lock; the guard narrows
        # Optional[Any] and is behavior-equivalent.
        view = self.view_instance
        if view is None:  # pragma: no cover — caller guarantees a mounted view
            return
        # Auto-skip when no public assigns changed (same rule as
        # dispatch_event). This keeps a deferred side-effect-only handler
        # from triggering an unnecessary render frame on the client.
        # _resolve_skip_render owns the skip decision (#2834/#2847) — this
        # twin previously read the two flags inline and resolved the
        # collision the pre-#2834 way: with BOTH flags set the noop branch
        # won, silently dropping the forced full render AND leaking
        # ``_force_full_html`` into a later unrelated turn (the #1646
        # "hatch dropped" class). The helper consumes ``_skip_render``
        # whenever set and lets ``_force_full_html`` win.
        skip_render = _resolve_skip_render(view)
        force_html = getattr(view, "_force_full_html", False)
        if not skip_render and not force_html:
            post_assigns = _snapshot_assigns(view)
            if pre_assigns == post_assigns and not rows_written(view):
                skip_render = True
            else:
                view._changed_keys = _compute_changed_keys(pre_assigns, post_assigns)

        # The released event was authorized at entry; the root's declared
        # state is committed before its frame (ADR-038 E3).
        snapshot_fields: Dict[str, Any] = {}
        runtime = getattr(self, "_runtime", None)
        try:
            committed = runtime is not None and await runtime.commit_explicit_turn(
                view, source="event"
            )
            if committed and runtime is not None:
                snapshot_fields = await runtime._explicit_event_snapshot(view)
        finally:
            self._end_explicit_turn(view)
        if not committed or runtime is None:
            return

        from ._async_batch import AsyncBatch

        if skip_render:
            # (_skip_render was already consumed by _resolve_skip_render —
            # it is the single owner of that reset, #2834/#2847.)
            # The answer advertises the captured batch by its token, which the
            # client completes on ``async_complete`` (#4309).
            async_batch = AsyncBatch(view)
            # One frame: the acknowledgement and the queued effects (#3658).
            await self._send_noop(
                async_batch=async_batch.token, ref=event_ref, snapshot_fields=snapshot_fields
            )
            # Unconditional, like the runtime twin (#1887): this is what
            # actually starts the work ``start_async`` queued (#2946). No-op
            # when nothing is queued.
            runtime._dispatch_async_work(event_name, async_batch)
            return

        # Render + diff (mirrors the simpler arm of dispatch_event).
        from .sync_turn import run_sync_step

        _gcd = view.get_context_data
        _skip_thread = inspect.iscoroutinefunction(_gcd) or getattr(view, "sync_safe", False)
        t0 = time.perf_counter()
        try:
            if _skip_thread:
                if inspect.iscoroutinefunction(_gcd):
                    await _gcd()
                else:
                    run_sync_step(view, "render", _gcd)
                with profiler.profile(profiler.OP_RENDER):
                    html, patches, version = view.render_with_diff()
            else:

                def _sync_context_and_render() -> Any:
                    run_sync_step(view, "render", _gcd)
                    with profiler.profile(profiler.OP_RENDER):
                        return view.render_with_diff()

                html, patches, version = await sync_to_async(_sync_context_and_render)()
        except Exception as exc:  # noqa: BLE001
            self._log_view_hook_failure(
                view, exc, "Deferred-activity render failed for %s", event_name, traceback=True
            )
            return
        # Consume the force flag (one render per set_changed_keys()/_force_full_html,
        # #1981) — mirrors the runtime's reset in _render_and_send; without it the
        # flag leaks and every subsequent turn force-renders.
        if getattr(view, "_force_full_html", False):
            view._force_full_html = False
        _render_ms = (time.perf_counter() - t0) * 1000

        patch_list = None
        if patches is not None:
            patch_list = fast_json_loads(patches) if patches else []

        async_batch = AsyncBatch(view)
        if patch_list is not None:
            # Render-send: arm recovery so _recovery_version tracks this deferred
            # render's version (#1817). ``html`` is the pre-strip render.
            await self._send_update(
                patches=patch_list,
                version=self._next_version_armed(html),
                event_name=event_name,
                async_batch=async_batch.token,
                source="event",
                ref=event_ref,
                timing={"render": _render_ms},
                snapshot_fields=snapshot_fields,
            )
        else:
            # VDOM diff returned no patches — send full HTML like the
            # main path does. Mirrors the fallback branch so clients
            # behave identically for deferred vs live events.
            # Capture the PRE-STRIP html for recovery arming BEFORE the
            # strip/extract reassigns ``html`` (#1817 — _arm_recovery expects
            # the unstripped render, which handle_request_html strips on demand).
            recovery_html = html
            try:

                def _sync_strip_and_extract(raw_html: str) -> tuple[Any, Any]:
                    stripped = view._strip_comments_and_whitespace(raw_html)
                    content = view._extract_liveview_content(stripped)
                    return stripped, content

                html, html_content = await sync_to_async(_sync_strip_and_extract)(html)
            except Exception as exc:  # noqa: BLE001
                self._log_view_hook_failure(
                    view,
                    exc,
                    "Deferred-activity HTML strip/extract failed for %s",
                    event_name,
                    traceback=True,
                )
                return
            await self._send_update(
                html=html_content,
                version=self._next_version_armed(recovery_html),
                event_name=event_name,
                async_batch=async_batch.token,
                source="event",
                ref=event_ref,
                snapshot_fields=snapshot_fields,
            )
        # Unconditional for the same reason as the noop arm above (#2946).
        runtime._dispatch_async_work(event_name, async_batch)

    def _attach_debug_payload(
        self,
        response: Dict[str, Any],
        event_name: Optional[str] = None,
        performance: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Attach slim _debug payload to a WebSocket response when DEBUG is enabled.

        Only sends variables (which change per event), performance, and patches.
        Handler metadata is static and only sent on initial mount via
        get_debug_info() / window.DJUST_DEBUG_INFO.
        """
        from .config import debug_panel_enabled

        # DEBUG and ``debug_panel`` (on by default) — no panel, no payload.
        if not debug_panel_enabled():
            return

        if not self.view_instance:
            return

        try:
            debug_info = self.view_instance.get_debug_update()
            if event_name:
                debug_info["_eventName"] = event_name
            if performance:
                debug_info["performance"] = performance
            if "patches" in response:
                debug_info["patches"] = response["patches"]
            response["_debug"] = debug_info
        except Exception as e:
            logger.debug("Failed to attach debug payload: %s", e)

    def _get_client_ip(self) -> Optional[str]:
        """Extract the trustworthy client IP from the ASGI scope.

        Defaults to the real socket peer; ``X-Forwarded-For`` is honored only
        when ``DJUST_TRUSTED_PROXY_COUNT`` is set (peeled from the right). See
        :func:`djust._client_ip.resolve_client_ip` — this keeps a client from
        spoofing XFF to bypass per-IP rate limiting or poison a cooldown.
        """
        from ._client_ip import resolve_client_ip

        headers = dict(self.scope.get("headers", []))
        forwarded = headers.get(b"x-forwarded-for")
        fwd = forwarded.decode("utf-8") if forwarded else None
        client = self.scope.get("client")
        peer = client[0] if client else None
        return resolve_client_ip(fwd, peer)

    async def _refuse_outdated_client(self, data: Dict[str, Any]) -> None:
        """Make an outdated client reload: a ``reload`` frame, then close 4409 (#3658).

        Past ``RELOAD_BREAKER_LIMIT`` refusals of one session within
        ``RELOAD_BREAKER_SECONDS`` it closes with 4409 alone: a cached page
        shell keeps serving the old bundle, and another reload would loop
        (``_protocol.note_refusal``).
        """
        from ._protocol import anote_refusal, session_key_of

        reload = await anote_refusal(
            session_key_of(self.scope.get("session")), legacy_ws=data.get(PROTOCOL_FIELD) is None
        )
        logger.info(
            "WebSocket %s from a client speaking protocol %s (server speaks %s): %s",
            sanitize_for_log(str(data.get("type"))),
            sanitize_for_log(str(data.get(PROTOCOL_FIELD))),
            PROTOCOL_VERSION,
            "reload" if reload else "closed, no reload (refused again within the breaker window)",
        )
        if reload:
            await self.send_json(reload_frame())
        await self.close(code=PROTOCOL_CLOSE_CODE)

    def _log_per_ip_refusal(self, client_ip: str, max_per_ip: int) -> None:
        """Log why the per-IP limit refused this socket (close code 4429)."""
        from ._client_ip import _trusted_proxy_count

        if ip_tracker.in_cooldown(client_ip):
            reason = (
                "the address is in its reconnect cooldown after a rate-limit "
                "disconnect (LIVEVIEW_CONFIG['rate_limit']['reconnect_cooldown'])"
            )
        else:
            reason = (
                "the address already has %d open WebSockets on this process "
                "(LIVEVIEW_CONFIG['rate_limit']['max_connections_per_ip'])" % max_per_ip
            )
        headers = dict(self.scope.get("headers", []))
        proxy_note = ""
        if headers.get(b"x-forwarded-for") and _trusted_proxy_count() == 0:
            proxy_note = (
                ". The request carries X-Forwarded-For but DJUST_TRUSTED_PROXY_COUNT "
                "is 0, so every client behind the proxy counts as this one address; "
                "set DJUST_TRUSTED_PROXY_COUNT to the number of proxies in front of the app"
            )
        logger.warning(
            "WebSocket from %s refused with close code 4429: %s%s",
            client_ip,
            reason,
            proxy_note,
        )

    async def connect(self) -> None:
        """Handle WebSocket connection"""
        # Per-connection default: the socket is open until a close()/disconnect()
        # (or a send-after-close rejection) flips this. _send_frame still reads it
        # via getattr() so a directly-instantiated consumer (unit tests) is safe
        # before connect() runs.
        self._ws_close_sent = False

        # CSWSH defense (#653): reject the handshake *before* self.accept()
        # unless its Origin is this server's own origin (scheme, host, port)
        # or a trusted one (djust.security.origin). Defense in depth on top of
        # DjustMiddlewareStack's validator — the consumer-level check still
        # protects apps that route directly to LiveViewConsumer.
        from .security.origin import websocket_origin_rejection

        rejection = websocket_origin_rejection(self.scope)
        if rejection is not None:
            logger.warning(
                "WebSocket connection rejected: %s",
                sanitize_for_log(rejection),
            )
            await self.close(code=4403)
            return

        if await legacy_ws_cooldown(self.scope):
            await self.close(code=PROTOCOL_CLOSE_CODE)
            return

        await self.accept()

        from ._clock_loops import register_serving_loop

        register_serving_loop()

        # Generate session ID
        import uuid

        self.session_id = str(uuid.uuid4())

        # Per-IP connection limit and cooldown check
        self._client_ip = self._get_client_ip()
        rl_cfg = djust_config.get("rate_limit", {})
        if not isinstance(rl_cfg, dict):
            rl_cfg = {}
        if self._client_ip:
            max_per_ip = rl_cfg.get("max_connections_per_ip", 10)
            if not ip_tracker.connect(self._client_ip, max_per_ip):
                self._log_per_ip_refusal(self._client_ip, max_per_ip)
                await self.close(code=4429)
                return

        # Add to hot reload broadcast group
        await self.channel_layer.group_add("djust_hotreload", self.channel_name)

        # Initialize per-connection rate limiter
        self._rate_limiter = ConnectionRateLimiter(
            rate=rl_cfg.get("rate", 100),
            burst=rl_cfg.get("burst", 20),
            max_warnings=rl_cfg.get("max_warnings", 3),
            upload_rate=rl_cfg.get("upload_rate", 200),
            upload_burst=rl_cfg.get("upload_burst", 400),
        )

        # Send connection acknowledgment
        await self.send_json(
            {
                "type": "connect",
                "session_id": self.session_id,
                PROTOCOL_FIELD: PROTOCOL_VERSION,
                # The client refuses to send a frame over this (0 = no limit).
                "max_message_size": djust_config.get("max_message_size", 65536),
            }
        )

    async def disconnect(self, close_code: int) -> None:
        """Handle WebSocket disconnection"""
        from ._child_lifecycle import (
            discard_sticky_child,
            arelease_root_view,
            fire_view_disconnected,
        )

        self._disconnect_entered = True
        # The socket is gone — any frame a handler still tries to send from
        # here on would be rejected by the ASGI server (_send_frame drops it).
        self._ws_close_sent = True
        # Frames still waiting in the outbound buffer have nobody to reach.
        self._abandon_outbound()
        # Pushes deferred while the session was busy have nobody to reach
        # (#3001). First, so a later cleanup step that raises can't leave the
        # drain running.
        self._cancel_deferred_pushes()
        # A turn running on a view's lane finishes before its view is released,
        # as it did when frames ran one at a time in the receive loop; turns
        # still queued are dropped (#3252).
        lanes = self._lanes()
        for lane in lanes:
            lane.drop_queued()
        self._pending_uploads = {}
        self._aborted_uploads = {}
        for lane in lanes:
            await lane.quiesce()
        # A deferred save (``_save_policy``) writes what the views' last turns
        # changed, before ``disconnected()`` and the release: a clean close or
        # a graceful shutdown that closes the socket loses nothing.
        await _flush_states_of([self, *(slot.facade for slot in self._slot_map().values())])

        # Clear the tenant ContextVar bound at mount (Finding #6) so the
        # consumer task doesn't carry a stale tenant if the executor/context is
        # reused. No-op when tenants is unavailable.
        _bind_tenant(None)

        # Release observability registry entry first — it's weakly-held
        # anyway but explicit cleanup avoids a brief stale entry window.
        self._forget_observed_view(self)

        # Release IP connection slot
        client_ip = getattr(self, "_client_ip", None)
        if client_ip:
            ip_tracker.disconnect(client_ip)

        # Remove from hot reload broadcast group
        await self.channel_layer.group_discard("djust_hotreload", self.channel_name)

        # Every view on the socket is torn down: the page view, then each view
        # mounted beside it (#3252). ``consumers`` holds the page view's
        # consumer (this one) and the stand-in of each slot, which read and
        # write their own view's state through the same attribute names.
        slots = list(self._slot_map().values())
        self._slot_map().clear()
        for slot in slots:
            slot.closing = True
        consumers: List[Any] = [self, *(slot.facade for slot in slots)]
        mounted_views = [c.view_instance for c in consumers if c.view_instance is not None]
        for slot in slots:
            self._forget_observed_view(slot.facade)

        for consumer in consumers:
            await self._leave_view_groups(consumer)

        # Clean up presence tracking for every mounted view (#3250 review M3:
        # the views mounted beside the page view too, not only view_instance)
        await self._untrack_presence_of([*self._take_deferred_presence_untrack(), *mounted_views])

        for consumer in consumers:
            # Cancel tick task and wait for it to finish
            if consumer._tick_task:
                consumer._tick_task.cancel()
                try:
                    await consumer._tick_task
                except asyncio.CancelledError:
                    pass  # Expected when cancelling a running tick task during disconnect
                consumer._tick_task = None

        # Tear each mounted view down (#3244): each root is disposed with its
        # whole subtree, including async work, and its Rust live handles are
        # dropped.
        for view in mounted_views:
            # The view's ``disconnected()`` hook (#3007), before its release;
            # a cancellation during the hook still releases the view.
            try:
                await fire_view_disconnected(view)
            finally:
                await arelease_root_view(view, navigation=False, reason="view_disconnect")

        # Sticky LiveViews (Phase C Fix F2): drain any sticky children that
        # were staged on the consumer during a live_redirect but for which
        # ``_mount_page`` has not yet completed. Without this, a WS
        # disconnect mid-redirect (rare but reachable) leaves the preserved
        # sticky instances alive with their background tasks still running
        # on a "zombie" consumer whose view is gone.
        if self._sticky_preserved:
            for child in list(self._sticky_preserved.values()):
                discard_sticky_child(child)
            self._sticky_preserved = {}

        # Clean up session state (the live handles went with the views above)
        for consumer in consumers:
            consumer.view_instance = None
            # (#1919, Finding A) Also null the shared runtime's view so a later
            # re-mount on a reused consumer/runtime is never silently no-op'd by
            # ``dispatch_mount``'s ``if view_instance is not None`` idempotency guard.
            runtime = getattr(consumer, "_runtime", None)
            if runtime is not None:
                runtime.view_instance = None

    @owned_diagnostic_scope
    async def receive(
        self, text_data: Optional[str] = None, bytes_data: Optional[bytes] = None
    ) -> None:
        """Handle incoming WebSocket messages.

        One protected diagnostic scope per message (ADR-038 D-a): the
        catch-all below also receives failures from the verbs that bypass
        ``dispatch_message`` (``request_html``, ``live_redirect_mount``,
        ``mount_batch``, uploads, presence, ...), and
        ``handle_exception`` is value-free there unless the owner allows details.
        """
        logger.debug(
            "[WebSocket] receive called: text_data=%s, bytes_data=%s",
            text_data[:100] if text_data else None,
            bytes_data is not None,
        )

        try:
            # Check message size
            max_msg_size = djust_config.get("max_message_size", 65536)
            if bytes_data:
                raw_size = len(bytes_data)
            elif text_data:
                char_len = len(text_data)
                # Only skip encode when even worst-case (4 bytes/char) is under limit
                raw_size = (
                    char_len if char_len * 4 <= max_msg_size else len(text_data.encode("utf-8"))
                )
            else:
                raw_size = 0
            if max_msg_size and raw_size > max_msg_size:
                logger.warning("Message too large (%d bytes, max %d)", raw_size, max_msg_size)
                await self.send_error(
                    # The "Message too large (N bytes)" prefix is parsed by
                    # clients (signature-pad.js); keep it.
                    f"Message too large ({raw_size} bytes); the server's max_message_size "
                    f"is {max_msg_size}. Send files with UploadMixin, or raise "
                    "LIVEVIEW_CONFIG['max_message_size'].",
                    code="message_too_large",
                    limit=max_msg_size,
                )
                return

            # Check for binary upload frames
            if bytes_data and len(bytes_data) >= 17:
                # Check if this looks like an upload frame (first byte is 0x01-0x03)
                frame_type = bytes_data[0]
                if frame_type in (0x01, 0x02, 0x03):
                    # Rate-account upload frames BEFORE dispatch (#F17). The
                    # global gate below "applies to ALL message types (#107)",
                    # but binary upload frames used to early-return here without
                    # passing it — leaving the highest-volume message class
                    # unthrottled and never tripping the abuse-disconnect. Use a
                    # dedicated higher-ceiling upload bucket so legitimate
                    # high-volume uploads aren't throttled, while a flood still
                    # depletes the bucket → should_disconnect() → close(4429).
                    if not self._rate_limiter.check_upload():
                        if self._rate_limiter.should_disconnect():
                            logger.warning("Upload-frame rate limit exceeded, disconnecting client")
                            client_ip = getattr(self, "_client_ip", None)
                            if client_ip:
                                _rl = djust_config.get("rate_limit", {})
                                cooldown = (
                                    _rl.get("reconnect_cooldown", 5) if isinstance(_rl, dict) else 5
                                )
                                ip_tracker.add_cooldown(client_ip, cooldown)
                            await self.close(code=4429)
                            return
                        await self.send_json(
                            {
                                "type": "rate_limit_exceeded",
                                "message": "Too many upload frames, some are being dropped",
                            }
                        )
                        return
                    await self._handle_upload_frame(bytes_data)
                    return

            # Decode message
            if bytes_data:
                data = msgpack.unpackb(bytes_data, raw=False)
            else:
                # text_data is Optional[str] per the Channels signature; in the
                # no-binary branch a real frame always carries text. Behavior is
                # preserved verbatim (a None here raises TypeError, caught by the
                # surrounding handler, exactly as before this annotation).
                data = json.loads(text_data)  # type: ignore[arg-type]

            msg_type = data.get("type")

            # Global rate limit check — applies to ALL message types (#107)
            if not self._rate_limiter.check(msg_type or "unknown"):
                if self._rate_limiter.should_disconnect():
                    logger.warning("Rate limit exceeded, disconnecting client")
                    client_ip = getattr(self, "_client_ip", None)
                    if client_ip:
                        _rl = djust_config.get("rate_limit", {})
                        cooldown = _rl.get("reconnect_cooldown", 5) if isinstance(_rl, dict) else 5
                        ip_tracker.add_cooldown(client_ip, cooldown)
                    await self.close(code=4429)
                    return
                refusal: Dict[str, Any] = {
                    "type": "rate_limit_exceeded",
                    "message": "Too many messages, some events are being dropped",
                }
                if msg_type == "event":
                    # The dropped event's ref settles its pending request on
                    # the client (#4309); without it the request never ends.
                    refusal.update(_echoed_ref(data))
                await self.send_json(refusal)
                return

            # ---- Frame routing (#1852) -------------------------------------
            # Runtime-owned verbs are routed through the SINGLE
            # ``ViewRuntime.dispatch_message`` chokepoint (runtime.py:246) so a
            # future security/policy control added there auto-applies to the WS
            # transport (the SSE transport already routes every inbound frame
            # through ``dispatch_message``). Everything else is an explicit,
            # documented WS-only extension set delegated to bespoke consumer
            # handlers.
            #
            # ROUTED via dispatch_message (RUNTIME_OWNED_VERBS):
            #   * url_change  — wire-blind, fully shared with SSE since #1237.
            #   * event       — flipped onto the runtime in ADR-022 Iter 2 Phase
            #     2.3b (#1907, THE FLIP). Phase 2.3a grew ``dispatch_event`` into a
            #     functional SUPERSET of the (now deleted) bespoke
            #     ``_handle_event_inner``: the ``event_context`` render-lock +
            #     #1677 origin + PerformanceTracker/SQL observability,
            #     ``view_id`` sticky-child + ``component_id`` LiveComponent
            #     routing, ``dj_activity`` gate + flush,
            #     #1466 session state-save + ADR-018 sticky-child save, #1777
            #     reauth, #700 identity push-only auto-skip, patch compression,
            #     ``_force_full_html`` + ``embedded_update`` framing, the #1788/
            #     #1858 consumer-owned wire version + recovery arming (via the
            #     ``next_client_version`` hook), and the per-render observability
            #     (DJE-053 warning + ``record_handler_timing`` +
            #     ``_emit_full_html_update`` signal, via the ``on_render_emitted``
            #     / ``on_handler_timing`` hooks). One event path, not two (#1646).
            #
            #   * mount       — flipped onto the runtime in ADR-022 Iter 3 Phase
            #     3.3b (#1919, THE MOUNT FLIP). Phases 3.0-3.3a grew
            #     ``dispatch_mount`` into a functional SUPERSET of the (now
            #     deleted) bespoke ``_mount_page`` body: the F22 view resolver,
            #     pre-mount auth+tenant sequence (``run_pre_mount_auth`` via
            #     ``_check_auth``), ``on_mount`` hooks, session/signed-snapshot
            #     state restore (#1466/#1552), post-mount object-permission
            #     (ADR-017), ``handle_params``, the no-arm mount
            #     wire version (``next_mount_version``, Finding C), the sticky_hold
            #     pre-mount frame (``on_mount_render_ready``, Finding B residual),
            #     the auth verdict→close finalize (``finalize_mount_auth``, Finding
            #     E), the WS post-mount channel-layer wiring + tick + flags
            #     (``on_view_mounted``, Finding B residual), and the 2-queue
            #     mount-time drain. One mount path, not two — the #1646 mount
            #     convergence COMPLETE.
            #
            # WS-ONLY EXTENSION SET (no runtime equivalent; binary upload
            # frames 0x01/0x02/0x03 are handled above before decode):
            #   mount_batch, ping, live_redirect_mount, upload_register,
            #   upload_resume, request_html. The time-travel and bug-capture
            #   share frames were removed in 2.0 (#4184): an old client that
            #   still sends one gets the unknown-message-type refusal below.
            if msg_type in MOUNT_VERBS and not frame_protocol_ok(data):
                # #3658: an outdated (cached) bundle. Old clients reload on
                # the hot-reload frame; new ones do not reconnect after 4409.
                await self._refuse_outdated_client(data)
                return
            if msg_type in self.RUNTIME_OWNED_VERBS:
                # Runtime-owned: route through the dispatch_message chokepoint
                # rather than calling the bespoke handler directly, so future
                # chokepoint-level controls cover this verb on the WS path. The
                # membership check (not a hardcoded ``== "url_change"``) makes
                # ``RUNTIME_OWNED_VERBS`` LOAD-BEARING (#1852): adding a verb to
                # the set automatically routes it here, and the contract test
                # (``TestRuntimeOwnedVerbsContract``) fails if the set and this
                # arm ever drift. This is the FIRST arm, so ``event`` (#1907) AND
                # ``mount`` (#1919, THE MOUNT FLIP) both land here — NOT the deleted
                # ``elif`` arms that used to call the bespoke event /
                # mount handlers.
                await self._route_runtime_owned(data)
            elif msg_type == "mount_batch":
                await self.handle_mount_batch(data)
            elif msg_type == "unmount":
                await self.handle_unmount(data)
            elif msg_type == "ping":
                # The client pings every 30 s, and the ping is the presence
                # heartbeat (there is no separate heartbeat frame): without
                # it a tracked user expired after PRESENCE_TIMEOUT (60 s) on an
                # open page (#2968). Refreshed before the pong, so the pong
                # means the heartbeat landed. Every mounted view is refreshed,
                # not only the page view (#3252, #3254).
                if any(getattr(v, "_presence_tracked", False) for v in self._mounted_views()):
                    await self.handle_presence_heartbeat(data)
                await self.send_json({"type": "pong"})
                from ._idle_sleep import sleep_if_idle

                for consumer in self._view_consumers():
                    await sleep_if_idle(consumer.view_instance, consumer._render_lock)
            elif msg_type == "live_redirect_mount":
                await self.handle_live_redirect_mount(data)
            elif msg_type == "upload_register":
                await self._route_to_view(data, "_handle_upload_register")
            elif msg_type == "upload_resume":
                await self._route_to_view(data, "_handle_upload_resume")
            elif msg_type == "request_html":
                await self._route_to_view(data, "handle_request_html")
            else:
                logger.warning("Unknown message type: %s", msg_type)
                await self.send_error(f"Unknown message type: {msg_type}")

        except json.JSONDecodeError as e:
            error_msg = f"Invalid JSON in WebSocket message: {str(e)}"
            logger.error(error_msg)
            await self.send_error(_safe_error(error_msg, "Invalid message format"))
        except Exception as e:
            # Handle exception: logs (with stack trace only in DEBUG) and returns safe response
            response = handle_exception(
                e,
                error_type="default",
                logger=logger,
                log_message="Error in WebSocket receive",
            )
            await self.send_json(response)
        finally:
            # A mount frame replaced the views mounted before it: now that the
            # replacement has mounted (or failed to), their presence goes (#3254).
            await self._flush_deferred_presence_untrack()

    async def _refuse_unmounted_target(self, data: Dict[str, Any]) -> None:
        """Answer a frame addressed to a view that is not mounted (#3252).

        The frame is not run on any other view. An ``event`` keeps its ``ref``
        so the client can settle the request it sent.
        """
        fields: Dict[str, Any] = {}
        ref = data.get("ref")
        if type(ref) is int or type(ref) is float:
            try:
                fields["ref"] = int(ref)
            except (ValueError, OverflowError):
                # A forged NaN/infinity ref is not echoed; the refusal still goes out.
                pass
        # ``view_unavailable``, as the SSE transport answers (additive).
        await self.send_error(
            "View not mounted. Please reload the page.", code="view_unavailable", **fields
        )

    async def _route_runtime_owned(self, data: Dict[str, Any]) -> None:
        """Send a runtime-owned frame (``mount``, ``event``, ``url_change``) to its view.

        A ``mount`` without a ``target_id`` mounts the page view, replacing
        the views mounted before it. One with a ``target_id`` adds a view
        beside them (#3252). ``event`` and ``url_change`` run on the view their
        ``target_id`` names; without one, on the page view.
        """
        if data.get("type") == "mount":
            if data.get("target_id") is not None:
                await self._mount_slot(data)
            else:
                await self._dispatch_runtime_owned(data)
            return
        consumer = self._route_consumer(data)
        if consumer is None:
            await self._refuse_unmounted_target(data)
            return
        queued = self._queue_on_lane(consumer, "", data)
        if queued is None:
            await self._refuse_busy_view(data)
            return
        if queued:
            return
        await consumer._dispatch_runtime_owned(data)

    async def _route_to_view(self, data: Dict[str, Any], handler: str) -> None:
        """Run the consumer handler ``handler`` for the view ``data`` addresses."""
        consumer = self._route_consumer(data)
        if consumer is None:
            await self._refuse_unmounted_target(data)
            return
        if handler in ("_handle_upload_register", "_handle_upload_resume"):
            self._note_upload_owner(data.get("ref"), consumer)
        queued = self._queue_on_lane(consumer, handler, data)
        if queued is None:
            stopped = self._finish_queued_upload(handler, data, consumer)
            await self._refuse_busy_view(data)
            await self._fail_stopped_upload(consumer, stopped)
            return
        if queued:
            return
        stopped = None
        try:
            await getattr(consumer, handler)(data)
        finally:
            stopped = self._finish_queued_upload(handler, data, consumer)
        await self._fail_stopped_upload(consumer, stopped)

    #: Uploads whose ``upload_register`` / ``upload_resume`` is queued on a view's
    #: lane remembered at most this many at a time (#3252).
    _MAX_PENDING_UPLOADS = 256

    def _note_upload_owner(self, ref: Any, consumer: Any) -> None:
        """Remember which view an upload ref was registered for, before it has run.

        The upload's binary frames carry only the ref. A register that is still
        queued on its view's lane has not put the ref in that view's manager, so
        without this the chunks that follow it would be routed to the wrong view
        and lost.
        """
        if not isinstance(ref, str) or not ref:
            return
        pending: Dict[str, Any] = getattr(self, "_pending_uploads", None) or {}
        self._pending_uploads = pending
        pending.pop(ref, None)
        pending[ref] = consumer
        while len(pending) > self._MAX_PENDING_UPLOADS:
            pending.pop(next(iter(pending)))

    def _finish_queued_upload(self, handler: str, data: Dict[str, Any], consumer: Any) -> Any:
        """An ``upload_register`` / ``upload_resume`` has run (or was refused): its
        ref no longer needs the pending map, and an upload that was stopped while
        its register waited is cancelled now that its entry exists.

        Returns the entry so cancelled when it was still live (its view's
        ``handle_upload_failed`` is due, #4312; see :meth:`_fail_stopped_upload`),
        else None.
        """
        if handler not in ("_handle_upload_register", "_handle_upload_resume"):
            return None
        ref = data.get("ref")
        if not isinstance(ref, str):
            return None
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        if ref in (getattr(self, "_aborted_uploads", None) or {}):
            manager = getattr(getattr(consumer, "view_instance", None), "_upload_manager", None)
            if manager is not None:
                entry = _live_upload_entry(manager, ref)
                manager.cancel_upload(ref)
                return entry
        return None

    async def _fail_stopped_upload(self, consumer: Any, entry: Any) -> None:
        """Tell the view an upload the busy-view path stopped has failed (#4312).

        The browser was told ``error`` ("The view is busy..."); the view hears
        ``handle_upload_failed(name, entry, "error")``. Nothing for ``None``.
        """
        if entry is None:
            return
        manager = getattr(getattr(consumer, "view_instance", None), "_upload_manager", None)
        if manager is not None:
            await consumer._run_upload_hook(manager, _UPLOAD_FAILED, entry, "error")

    def _forget_upload(self, ref: Any) -> None:
        """An upload ended (complete, cancel, error): drop what is remembered of it."""
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        (getattr(self, "_aborted_uploads", None) or {}).pop(ref, None)

    def _forget_uploads_of(self, consumer: Any) -> None:
        """A view is released: nothing remembered for it outlives it."""
        pending = getattr(self, "_pending_uploads", None) or {}
        for ref in [r for r, owner in pending.items() if owner is consumer]:
            pending.pop(ref, None)
        aborted = getattr(self, "_aborted_uploads", None) or {}
        for ref in [r for r, owner in aborted.items() if owner is consumer]:
            aborted.pop(ref, None)

    def _upload_queue_budget(self) -> int:
        """Bytes of upload frames a busy view's lane may hold (#3252).

        ``rate_limit.upload_burst`` frames (default 400) of ``max_message_size``
        (default 64 KiB), about 25 MiB: what the connection's upload rate limit
        lets a client send in one burst, so an ordinary upload of a default-sized
        file (10 MB, 160 chunks of 63 KiB) fits behind a busy view many times over.
        """
        rate_limit = djust_config.get("rate_limit", {})
        burst = rate_limit.get("upload_burst", 400) if isinstance(rate_limit, dict) else 400
        size = djust_config.get("max_message_size", 65536)
        burst = burst if type(burst) is int and burst > 0 else 400
        size = size if type(size) is int and size > 0 else 65536
        return burst * size

    def _lanes(self) -> List["ViewLane"]:
        """The lane of the page view and of each view beside it that has one."""
        owners = [self, *(slot.facade for slot in list(self._slot_map().values()))]
        lanes = [getattr(owner, "_lane", None) for owner in owners]
        return [lane for lane in lanes if lane is not None]

    def _cancel_lanes(self) -> None:
        for lane in self._lanes():
            lane.cancel()

    async def _refuse_busy_view(self, data: Dict[str, Any]) -> None:
        """Answer a frame for a view that already has as many turns waiting as it may."""
        fields: Dict[str, Any] = {"code": "view_busy", **_echoed_ref(data)}
        if isinstance(data.get("target_id"), str):
            fields["target_id"] = data["target_id"]
        # Which event was dropped, so the application can decide to send it
        # again: the frame is refused, not queued, and the client does not retry.
        if isinstance(data.get("event"), str):
            fields["event"] = data["event"][:100]
        await self.send_error("This view is busy. Try again in a moment.", **fields)

    def _queue_on_lane(self, consumer: Any, handler: str, data: Dict[str, Any]) -> Optional[bool]:
        """Queue a frame on its view's lane instead of running it here (#3252).

        True when queued; None when the view's lane is full (the caller refuses
        the frame); False when the frame is to run inline. A socket that hosts several views runs each view's
        frames on a lane of its own, one at a time and in order, so a slow
        handler in one view does not hold up the frames of the others. A socket
        with one view, and no turns left on its lane, runs the frame inline in
        the receive loop exactly as before.
        """
        lane = getattr(consumer, "_lane", None)
        if lane is None:
            if not self._slot_map():
                return False
            lane = consumer._lane = ViewLane()
        elif not self._slot_map() and not lane.busy():
            return False
        return True if lane.submit(consumer._run_lane_item, (handler, data)) else None

    @owned_diagnostic_scope
    async def _run_lane_item(self, item: Tuple[str, Dict[str, Any]]) -> None:
        """Run one queued frame for the view ``self`` runs, as ``receive`` would.

        ``handler`` is the consumer method of a view-addressed verb, or empty
        for a runtime-owned one (``event``, ``url_change``). A failure answers
        with the same protected error ``receive`` sends.
        """
        handler, data = item
        try:
            if handler:
                stopped = None
                try:
                    await getattr(self, handler)(data)
                finally:
                    stopped = _real_consumer(self)._finish_queued_upload(handler, data, self)
                await _real_consumer(self)._fail_stopped_upload(self, stopped)
            else:
                await self._dispatch_runtime_owned(data)
        except Exception as e:
            response = handle_exception(
                e,
                error_type="default",
                logger=logger,
                log_message="Error in WebSocket receive",
            )
            await self.send_json(response)

    async def _mount_page(
        self,
        data: Dict[str, Any],
        sticky_preserved: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Mount a view on this consumer through :class:`ViewRuntime`.

        ``receive()`` routes a ``mount`` frame through
        :meth:`_dispatch_runtime_owned` -> ``dispatch_message`` ->
        ``dispatch_mount``; this is the entry point of the two WS-only callers that
        pass the extra keyword arguments: :meth:`handle_live_redirect_mount` (its
        ``sticky_preserved`` makes the ``sticky_hold`` frame precede the mount frame)
        and :meth:`_mount_one` (the ``mount_batch`` collector). It releases the old
        view, runs the mount, and reads the mounted view back.

        Three flip findings (ADR-022 Iter 3) handled here / by the runtime:

        * **(A) Idempotency reset** — ``dispatch_mount`` early-returns when
          ``runtime.view_instance is not None`` (the legacy GET-mount double-fire
          guard). The consumer nulls ``self.view_instance`` on disconnect /
          auth-fail / ``live_redirect`` teardown but NEVER ``runtime.view_instance``,
          so a re-mount on a runtime that already mounted once would silently
          no-op (the #560-class landmine). We null ``runtime.view_instance`` BEFORE
          dispatching so every (re-)mount actually runs.
        * **(B) Ownership inverts** — ``url_change`` / ``event`` mirror
          consumer→runtime; ``mount`` CREATES the view (runtime→consumer), so we
          read back ``self.view_instance = runtime.view_instance`` after dispatch.
          The WS post-mount consumer attrs (``_view_group`` / ``_tick_task`` /
          presence + db_notify groups / ``_sticky_preserved``)
          are written onto the consumer by the ``on_view_mounted`` /
          ``on_mount_render_ready`` transport hooks during the runtime mount.
        * **(C) Mount wire version** — the ``next_mount_version`` hook stamps the
          consumer-owned monotonic ``_next_version()`` WITHOUT arming request_html
          recovery (mount establishes the baseline; it has no prior frame to
          recover to).
        """
        # A page mount on a socket that already has views replaces them
        # (#3245): tear them down first. A view mounted with a ``target_id``
        # (lazy hydration, a ``mount_batch`` entry) is a slot beside the others
        # and never comes through here (#3252).
        await self._release_before_mount()
        runtime = self._get_runtime()
        # (A) Null the runtime's view BEFORE dispatch so a reconnect / live_redirect
        # re-mount is never silently no-op'd by the idempotency early-return.
        runtime.view_instance = None

        # Thread the WS-only direct-caller kwargs into the shape dispatch_mount +
        # its hooks read:
        #   * ``sticky_preserved`` — the ``on_mount_render_ready`` hook reads
        #     ``consumer._sticky_preserved`` (set by handle_live_redirect_mount
        #     already; set it here too for any direct caller passing the kwarg).
        #   * ``state_snapshot`` — ``dispatch_mount`` reads ``data.get("state_snapshot")``
        #     (handle_live_redirect_mount already puts it in ``data``; thread the
        #     kwarg in for direct callers without mutating the caller's dict).
        if sticky_preserved is not None:
            self._sticky_preserved = sticky_preserved
        if state_snapshot is not None and data.get("state_snapshot") is None:
            data = {**data, "state_snapshot": state_snapshot}

        await runtime.dispatch_mount(data)

        # (B) Mount creates the view on the runtime — read it back onto the consumer
        # so disconnect cleanup, request_html recovery, upload/presence handlers,
        # and the batch collector all see the freshly-mounted view (or ``None`` on
        # an auth/hook block, which dispatch_mount cleared on the runtime).
        self.view_instance = runtime.view_instance

    async def _mount_one(
        self, data_view: Dict[str, Any]
    ) -> tuple[bool, Dict[str, Any], Optional[str], Optional[Dict[str, Any]], List[Any]]:
        """Mount + render a single view and return a payload WITHOUT sending.

        Collector seam for :meth:`handle_mount_batch`. Delegates to
        ``_mount_page`` but replaces ``send_json`` on this consumer with
        a capture list so no frames actually flow to the client. The
        caller aggregates captured frames into a single ``mount_batch``
        frame.

        Returns a ``(success: bool, payload: dict, error: Optional[str],
        navigate_frame: Optional[dict], push_events: list)`` tuple:

        - ``success=True`` and ``payload`` is the captured ``mount`` frame
          merged with the caller-supplied ``target_id``.
        - ``success=False`` and ``error`` is the human-readable error
          message; the caller stashes ``{target_id, view, error}`` in the
          batch frame's ``failed[]`` array.
        - ``navigate_frame`` (Fix #4): when the view's ``on_mount`` hook
          or auth stage redirects, ``_mount_page`` emits a
          ``{"type":"navigate","to":...}`` frame instead of a ``mount``
          frame. The collector preserves it so
          ``handle_mount_batch`` can forward the redirect to the client
          in the batch response — without this, the frame was silently
          dropped and the user was never redirected.
        - ``push_events`` (Fix #1295): ``push_event`` frames captured
          during mount. When ``mount()`` calls ``push_event()``,
          ``_flush_push_events`` fires with ``send_json`` swapped for the
          collector, so push events land in ``captured[]``.  The caller
          flushes them after the batch response so they reach the client.

        Isolation: errors in one view MUST NOT propagate and kill the
        batch (see plan §2.3 "atomicity relaxed").
        """
        target_id = data_view.get("target_id") or ""
        view_path = data_view.get("view") or ""

        # The view is mounted as a slot of the socket (#3252): beside the page
        # view and the batch's other views, none of which it replaces. Its
        # frames are collected instead of sent, so the caller can aggregate
        # them into one ``mount_batch`` reply. An entry that names no (or an
        # unusable) ``target_id`` is not addressable by the client afterwards,
        # but is still mounted, under an id of the server's own.
        captured: list = []
        key = target_id if valid_target_id(target_id) else f"batch-{uuid.uuid4().hex}"
        failed = {"target_id": target_id, "view": view_path}
        slot, refusal = await self._open_slot(key)
        if slot is None:
            return False, failed, refusal or "mount failed", None, []
        slot.capture = captured
        # Auth/hook redirects inside the batch must NOT close() the socket
        # (that would kill the sibling views and the collected navigate[], and
        # reconnect-storm the client): a slot mount never closes it. The
        # redirect's navigate frame is collected into navigate[], so a batched
        # login-required view is reported as a redirect, not a bypass.
        try:
            await self._run_slot_mount(slot, data_view, via_message=False)
        except Exception as exc:  # noqa: BLE001 — isolate per-view failures
            # ADR-038: the failed view may never have become view_instance, so
            # its owner is the class the batch entry names, resolved by the
            # shared allowlist-first resolver. An unresolvable class, or an
            # owner that does not allow details, keeps both the log and
            # failed[] value-free.
            from .security.mount import resolve_view_class

            resolution = resolve_view_class(view_path)
            from ._exposure_diagnostics import diagnostics_policy_allows

            details_allowed = (
                bool(resolution)
                and diagnostics_policy_allows(resolution.view_class)
                and diagnostics_policy_allows(self.view_instance)
            )
            if details_allowed:
                logger.exception(
                    "mount_batch: _mount_one raised for view %s",
                    sanitize_for_log(view_path),
                )
            else:
                logger.error("Protected view operation failed")
            from django.conf import settings as _settings

            # Fix #12 — do not leak exception text in production. In
            # DEBUG mode an owner that allows details gets a truncated string
            # to help diagnose template / auth errors; any other owner never does.
            safe_err = "mount failed"
            if details_allowed and getattr(_settings, "DEBUG", False):
                safe_err = str(exc)[:200]
            return False, failed, safe_err, None, []
        finally:
            slot.capture = None

        # Extract the successful mount frame; any "error" frame means failure.
        # Fix #4: capture "navigate" frames too — those are emitted when
        # auth or on_mount hooks redirect instead of mounting, and were
        # previously silently dropped.
        # Fix #1295: also capture the push events mount() queued (a ``render``
        # frame's effects since #3658): they are sent with send_json swapped for
        # _collect, so they land in captured[]. Extract them and
        # return them so handle_mount_batch can flush them after the batch
        # response (they'd otherwise be silently dropped).
        mount_frame = None
        error_frame = None
        navigate_frame = None
        refused_frame = None
        push_events: list = []
        for frame in captured:
            ftype = frame.get("type")
            if ftype == "mount":
                mount_frame = frame
            elif ftype == "error":
                error_frame = frame
            elif ftype == "view_refused":
                refused_frame = frame
            elif ftype == "render":
                # #3658: a refused mount's navigate is an effect; the batch
                # reply keeps reporting it in ``navigate[]``. The other effects
                # (push events mount() queued) go out after the reply.
                kept = []
                for effect in frame.get("effects") or []:
                    if effect.get("kind") == "navigate" and navigate_frame is None:
                        navigate_frame = {"type": "navigate", "to": effect.get("to")}
                    else:
                        kept.append(effect)
                if kept:
                    push_events.append({**frame, "effects": kept})

        if refused_frame is not None:
            # Refused (login, permission, ``on_mount`` redirect): reported for
            # this view alone, in ``refused[]``; the client shows it in the
            # view's container and no page navigates (#3252).
            return (
                False,
                {"target_id": target_id, "view": view_path},
                None,
                {**refused_frame, "target_id": target_id, "view": view_path},
                push_events,
            )

        if navigate_frame is not None:
            # Redirect — surface through the batch response so the
            # client dispatcher can navigate. target_id is included so
            # the client can associate the redirect with the originating
            # lazy element.
            nav_payload = dict(navigate_frame)
            nav_payload["target_id"] = target_id
            nav_payload["view"] = view_path
            return (
                False,
                {"target_id": target_id, "view": view_path},
                None,
                nav_payload,
                push_events,
            )

        if error_frame is not None:
            err_msg = error_frame.get("message", "mount failed")
            return False, {"target_id": target_id, "view": view_path}, err_msg, None, push_events

        if mount_frame is None:
            return (
                False,
                {"target_id": target_id, "view": view_path},
                "mount produced no frame",
                None,
                push_events,
            )

        # Inject target_id for client-side per-view DOM targeting.
        mount_frame["target_id"] = target_id
        return True, mount_frame, None, None, push_events

    def _max_slots(self) -> int:
        """How many views may be mounted beside the page view."""
        from ._view_slots import DEFAULT_MAX_SLOTS

        limit = djust_config.get("max_views_per_connection", DEFAULT_MAX_SLOTS)
        return limit if type(limit) is int and limit > 0 else DEFAULT_MAX_SLOTS

    async def _open_slot(self, target_id: Any) -> Tuple[Optional["ViewSlot"], Optional[str]]:
        """Register an empty slot for a view about to mount (#3252).

        Returns ``(slot, None)``, or ``(None, reason)`` when the address is
        unusable or the socket hosts as many views as it may. A view already
        mounted under ``target_id`` is replaced: the same container hydrating
        again tears its previous view down, and only that one.
        """
        if not valid_target_id(target_id):
            return None, "Invalid mount target"
        slots = self._slot_map()
        previous = slots.get(target_id)
        if previous is not None:
            await self._release_slot(previous, reason="view_replaced", navigation=True)
        elif len(slots) >= self._max_slots():
            logger.warning("Refused a mount: this connection already hosts %d views", len(slots))
            return None, "Too many views on this connection"
        slot = ViewSlot(self, target_id)
        slots[target_id] = slot
        return slot, None

    async def _run_slot_mount(
        self, slot: "ViewSlot", data: Dict[str, Any], *, via_message: bool
    ) -> bool:
        """Mount the view of ``data`` into a slot; returns whether it mounted.

        The slot's own runtime does the mount (view resolution, auth, hooks,
        state restore, render), exactly as the page view's does: the slot is
        another root view. A refused or failed mount leaves no slot behind.
        ``via_message`` routes through the runtime's ``dispatch_message``
        chokepoint (a ``mount`` frame); the ``mount_batch`` collector calls
        ``dispatch_mount`` directly, as it always has.
        """
        runtime = slot.runtime
        # (#1919, Finding A) A mount must never be no-op'd by the idempotency
        # guard of ``dispatch_mount``.
        runtime.view_instance = None
        # A slot mount never closes the socket on an auth refusal: the socket
        # carries other views (``finalize_mount_auth`` reads this flag).
        slot.facade._mounting_in_batch = True
        try:
            if via_message:
                await runtime.dispatch_message({**data, "type": "mount"})
            else:
                await runtime.dispatch_mount(data, turn_source="batch")
        except Exception:
            slot.facade._mounting_in_batch = False
            await self._release_slot(slot, reason="mount_failed")
            raise
        slot.facade._mounting_in_batch = False
        # Mount CREATES the view on the runtime: read it back onto the slot.
        slot.facade.view_instance = runtime.view_instance
        if runtime.view_instance is None:
            # Refused (the verdict frame was sent) or failed: no view, no groups.
            await self._release_slot(slot, reason="mount_failed")
            return False
        return True

    async def _mount_slot(self, data: Dict[str, Any]) -> None:
        """Handle a ``mount`` frame that names a ``target_id`` (#3252).

        The view is added beside the page view and the other slots; none of
        them is torn down. Its ``mount`` reply carries the ``target_id``, and
        so does every later frame of that view.
        """
        slot, refusal = await self._open_slot(data.get("target_id"))
        if slot is None:
            await self.send_error(refusal or "mount failed")
            return
        await self._run_slot_mount(slot, data, via_message=True)

    async def handle_unmount(self, data: Dict[str, Any]) -> None:
        """Tear down one view the client no longer shows (#3252).

        ``{"type": "unmount", "target_id": ...}``. The page view and the other
        slots stay live. Unmounting a view that is not mounted is a no-op, so
        the client may send it for a container whose mount never completed.
        """
        target_id = data.get("target_id")
        if not valid_target_id(target_id):
            await self.send_error("Invalid unmount target")
            return
        slot = self._slot_map().get(target_id)
        if slot is None:
            return
        lane = getattr(slot.facade, "_lane", None)
        if lane is not None and lane.busy() and lane.submit(self._unmount_slot, slot):
            # Turns are queued or running for the view: it goes after them, on
            # its own lane, so the receive loop (and every other view) is not
            # held up waiting for them (#3252).
            return
        await self._release_slot(slot, reason="view_unmounted")

    async def _unmount_slot(self, slot: "ViewSlot") -> None:
        """Release a view from its own lane, once the turns before it have run."""
        if self._slot_map().get(slot.target_id) is slot:
            await self._release_slot(slot, reason="view_unmounted")

    async def handle_mount_batch(self, data: Dict[str, Any]) -> None:
        """Mount multiple views in one frame and reply with one batch frame.

        Wire format:
        - Inbound: ``{"type":"mount_batch", "views":[{view, params, url,
          target_id, has_prerendered}, ...], "client_timezone"}``.
        - Outbound: ``{"type":"mount_batch", "session_id", "views":[...
          per-view payload with target_id...], "failed":[{target_id,
          view, error}...], "navigate":[{target_id, view, to, ...}...]}``.

        The optional ``navigate`` array (Fix #4) carries redirect
        targets for views whose ``on_mount`` or auth stage returned a
        redirect. The client's ``case 'mount_batch':`` iterates
        ``navigate[]`` and dispatches each.

        Atomicity is relaxed: one view's failure does NOT abort the
        batch — survivors ship, failures are isolated in ``failed[]``.
        """
        views_list = data.get("views", [])
        if not isinstance(views_list, list):
            await self.send_error("mount_batch: 'views' must be a list")
            return

        client_timezone = data.get("client_timezone")

        # The batch's views are mounted beside the views already on the socket
        # (#3252): the page view and any view hydrated earlier stay live, and
        # each entry is a slot of its own (``_mount_one``). An entry whose
        # ``target_id`` names a view that is already mounted replaces that view
        # only.
        successes: list = []
        failures: list = []
        navigates: list = []
        refused: list = []
        all_push_events: list = []
        await self._mount_batch_entries(
            views_list, client_timezone, successes, failures, navigates, all_push_events, refused
        )

        response: Dict[str, Any] = {
            "type": "mount_batch",
            "session_id": self.session_id,
            PROTOCOL_FIELD: PROTOCOL_VERSION,
            "views": successes,
            "failed": failures,
        }
        if navigates:
            response["navigate"] = navigates
        if refused:
            response["refused"] = refused
        await self.send_json(response)

        # Fix #1295: flush push events that were captured during mount.
        # When mount() calls push_event(), the mount's effects frame is sent
        # with send_json swapped for _collect in _mount_one — so push events
        # land in captured[] instead of being sent. We extract them in
        # _mount_one and flush them here after the batch response.
        for frame in all_push_events:
            await self.send_json(frame)

    async def _mount_batch_entries(
        self,
        views_list: List[Any],
        client_timezone: Any,
        successes: list,
        failures: list,
        navigates: list,
        all_push_events: list,
        refused: Optional[list] = None,
    ) -> None:
        """Mount each ``mount_batch`` entry in order, sorting the outcomes."""
        for view_data in views_list:
            if not isinstance(view_data, dict):
                failures.append(
                    {
                        "target_id": "",
                        "view": "",
                        "error": "mount_batch entry is not a dict",
                    }
                )
                continue
            # Propagate shared client_timezone if not per-view.
            if client_timezone and "client_timezone" not in view_data:
                view_data = dict(view_data)
                view_data["client_timezone"] = client_timezone
            ok, payload, err, nav, push_events = await self._mount_one(view_data)
            if push_events:
                all_push_events.extend(push_events)
            if ok:
                successes.append(payload)
                continue
            if nav is not None:
                if nav.get("type") == "view_refused" and refused is not None:
                    refused.append(nav)
                else:
                    navigates.append(nav)
                continue
            failed = dict(payload)
            failed["error"] = err or "unknown"
            failures.append(failed)

    # ========================================================================
    # Embedded LiveView Rendering
    # ========================================================================

    def _render_embedded_child(self, child_view: Any) -> str:
        """
        Render an embedded child view's template and return the inner HTML.

        This re-renders just the child's template using Django's template engine,
        without going through the parent's VDOM at all.

        Thin shim over the module-level :func:`render_embedded_child_html` so the
        WS consumer and :class:`~djust.runtime.ViewRuntime` (ADR-022 Iter 2
        Phase 2.1) render embedded children through ONE implementation — the
        #1646 cure for the embedded-render subsystem. The pure (transport-blind)
        render core, including the security-hardened error path, lives in that
        function so there is no parallel copy to drift.
        """
        return render_embedded_child_html(child_view)

    # ========================================================================
    # File Upload Handling
    # ========================================================================

    def _scope_session_key(self) -> Optional[str]:
        """Django session key of this connection, or None when it has none.

        Identifies the owner of a resumable upload: recorded at
        ``upload_register`` and compared at ``upload_resume`` (and by the
        HTTP ``UploadStatusView``, which reads the same cookie session).
        """
        try:
            session = self.scope.get("session") if hasattr(self, "scope") else None
            if session is not None:
                # Channels' SessionMiddlewareStack makes the key available by
                # the time the WS message loop is running.
                key = getattr(session, "session_key", None)
                return key if isinstance(key, str) and key else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("failed to read the session key: %s", exc)
        return None

    def _upload_owner(self) -> Optional[Dict[str, str]]:
        """The owner an upload registered here is bound to: the explicit mount
        binding's principal and view (#4175). None when the connection has no
        mount binding (its key is the session alone)."""
        from .uploads.resumable import upload_owner

        runtime = getattr(self, "_runtime", None)
        binding = getattr(runtime, "_explicit_mount_binding", None)
        return upload_owner(binding) if binding is not None else None

    async def _handle_upload_register(self, data: Dict[str, Any]) -> None:
        """Handle upload_register message: client announces a file to upload."""
        if not self.view_instance:
            await self.send_error("View not mounted")
            return

        if (
            not hasattr(self.view_instance, "_upload_manager")
            or not self.view_instance._upload_manager
        ):
            await self.send_error("No uploads configured for this view")
            return

        # An upload is part of an event on HTTP (a POST through the view's
        # post()): what only post() runs applies to it as to every event.
        if await _post_only_rules_deny(self.view_instance):
            await self.send_error("Permission denied", code="permission_denied")
            return

        mgr = self.view_instance._upload_manager
        # Uploads past their ``timeout=`` free their places first (#4118).
        await self._expire_overdue_uploads(mgr)
        ref = data.get("ref", "")
        replaced = _live_upload_entry(mgr, ref) if isinstance(ref, str) else None
        entry = mgr.register_entry(
            upload_name=data.get("upload_name", ""),
            ref=data.get("ref", ""),
            client_name=data.get("client_name", ""),
            client_type=data.get("client_type", ""),
            client_size=data.get("client_size", 0),
            session_key=self._scope_session_key(),
            owner=self._upload_owner(),
        )

        if entry:
            self._arm_upload_deadline(mgr, entry.ref)
            await self.send_json(
                {
                    "type": "upload_registered",
                    "ref": entry.ref,
                    "upload_name": entry.upload_name,
                }
            )
            if replaced is not None and replaced is not entry:
                # A second register of a ref replaced the started upload: that
                # one ends here (#4312).
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, replaced, "error")
            await self._run_upload_hook(mgr, _UPLOAD_STARTED, entry)
        else:
            await self.send_error("Upload rejected (check file type, size, or max entries)")

    async def _handle_upload_resume(self, data: Dict[str, Any]) -> None:
        """Handle ``upload_resume`` — client-initiated resume of an
        upload whose state survived a WebSocket disconnect (#821 /
        ADR-010).

        Client payload:

            {"type": "upload_resume", "ref": "<upload_id>"}

        Reply (always a ``upload_resumed`` JSON message with one of
        three ``status`` values):

            {"type": "upload_resumed", "ref": "...",
             "status": "resumed" | "not_found" | "locked",
             "bytes_received": N, "chunks_received": [0, 1, 2, ...]}

        Owner-scoped access: the state entry's stored ``session_key`` must
        be present and match the current WS session and, for an explicit
        view, its stored owner must match this connection's mount binding
        (principal and view, #4175), else we reply ``not_found`` (same
        response as missing, so the reply does not reveal whether the id
        exists).
        """
        from .uploads.resumable import resolve_resume_request

        upload_id = data.get("ref") or data.get("upload_id")
        if not upload_id or not isinstance(upload_id, str):
            await self.send_error("upload_resume requires a ref")
            return
        resumed_entry = None

        session_key = self._scope_session_key()
        owner = self._upload_owner()

        # Active-ref check: is another in-flight upload using this id?
        active = False
        try:
            if self.view_instance and hasattr(self.view_instance, "_upload_manager"):
                mgr = self.view_instance._upload_manager
                if mgr is not None:
                    existing = mgr._entries.get(upload_id)
                    if existing and not existing._complete and not existing._error:
                        active = True
        except Exception:  # noqa: BLE001
            # Defensive — resume must never crash the consumer.
            logger.exception("upload_resume: active-ref check failed")

        # Snapshot the current ``active`` value into the ref-check callable
        # (mypy cannot infer a defaulted-param lambda, so use a typed nested def;
        # the default-arg capture preserves the original snapshot-at-build intent).
        def _active_ref(_uid: str, _a: bool = active) -> bool:
            return _a

        payload = resolve_resume_request(
            upload_id=upload_id,
            session_key=session_key,
            active_refs=_active_ref,
            owner=owner,
        )
        if (
            payload.get("status") == "resumed"
            and self.view_instance is not None
            and await _post_only_rules_deny(self.view_instance)
        ):
            # What only the view's post() runs applies to uploads too.
            payload = {
                "type": "upload_resumed",
                "ref": upload_id,
                "status": "not_found",
                "bytes_received": 0,
                "chunks_received": [],
            }
        if payload.get("status") == "resumed":
            # The state entry only says which chunks arrived; the chunks still
            # to come need the upload's live writer. Re-attach the upload
            # suspended when the old session closed (#2972). Without it — a
            # different process, an expired window, no matching slot — answer
            # not_found so the client restarts instead of sending chunks
            # nothing will accept.
            mgr = (
                getattr(self.view_instance, "_upload_manager", None) if self.view_instance else None
            )
            resumed = None
            try:
                if mgr is not None:
                    # Off the event loop: re-attaching may abort expired
                    # suspended uploads, which can be network I/O (S3).
                    resumed = await sync_to_async(mgr.resume_entry)(
                        upload_id, session_key, owner=owner
                    )
            except Exception:  # noqa: BLE001 — resume must never crash the consumer
                logger.exception("upload_resume: re-attaching the upload failed")
            if resumed is not None:
                self._arm_upload_deadline(mgr, upload_id)
                resumed_entry = resumed
            else:
                payload = {
                    "type": "upload_resumed",
                    "ref": upload_id,
                    "status": "not_found",
                    "bytes_received": 0,
                    "chunks_received": [],
                }
        await self.send_json(payload)
        if resumed_entry is not None:
            # A resumed upload starts again for the view too (#4312).
            await self._run_upload_hook(mgr, _UPLOAD_STARTED, resumed_entry)

    async def _handle_upload_frame(self, data: bytes) -> None:
        """Handle binary upload frame (chunk, complete, cancel)."""
        from .uploads import parse_upload_frame

        frame = parse_upload_frame(data)
        if not frame:
            if self.view_instance and hasattr(self.view_instance, "_upload_manager"):
                logger.warning("Invalid upload frame received")
            return

        ref = frame["ref"]
        aborted_owner = (getattr(self, "_aborted_uploads", None) or {}).get(ref)
        if aborted_owner is not None:
            # Do not route a late frame to the page's manager: its completion
            # cleanup would erase the marker before a queued register can
            # cancel this upload on its actual owner.
            from .uploads import build_progress_message

            message = build_progress_message(ref, 0, "error")
            message["error"] = "Upload cancelled because the view is busy."
            await aborted_owner.send_json(message)
            return
        owner = self._known_upload_owner(ref)
        lane = getattr(owner, "_lane", None) if owner is not None else None
        if lane is not None and lane.busy():
            # A view with turns queued or running keeps its uploads in order too:
            # the frames of an upload follow its register on the view's lane, so
            # they are never applied before the register has run (#3252). Only an
            # upload whose ref is known is queued (an unknown ref is answered
            # inline, as it always was), and what is queued is bounded in bytes.
            size = len(frame["data"]) if frame["type"] == "chunk" else 0
            if lane.submit(
                owner._run_lane_item,
                ("_handle_upload_frame_for_view", frame),
                size=size,
                budget=self._upload_queue_budget(),
            ):
                return
            await self._abort_busy_upload(owner, ref)
            return
        owner = owner if owner is not None else self._default_consumer()
        await type(self)._handle_upload_frame_for_view(owner, frame)

    async def _abort_busy_upload(self, owner: Any, ref: str) -> None:
        """A busy view's lane has no room for more of this upload: stop the upload.

        The client is told (an ``upload_progress`` error for the ref), the upload
        is cancelled if its entry exists (or when its queued register runs), and
        later frames of the ref are answered like those of an unknown upload. The
        upload fails visibly rather than losing chunks.
        """
        from .uploads import build_progress_message

        aborted: Dict[str, Any] = getattr(self, "_aborted_uploads", None) or {}
        self._aborted_uploads = aborted
        aborted[ref] = owner
        while len(aborted) > self._MAX_PENDING_UPLOADS:
            aborted.pop(next(iter(aborted)))
        (getattr(self, "_pending_uploads", None) or {}).pop(ref, None)
        manager = getattr(owner.view_instance, "_upload_manager", None)
        entries = getattr(manager, "_entries", None)
        stopped = None
        if manager is not None and isinstance(entries, dict) and ref in entries:
            stopped = _live_upload_entry(manager, ref)
            manager.cancel_upload(ref)
        message = build_progress_message(ref, 0, "error")
        message["error"] = "The view is busy and cannot take more of this upload; try again."
        await owner.send_json(message)
        # Queued on the view's lane past its byte budget: a hook is not refused.
        await self._fail_stopped_upload(owner, stopped)

    def _known_upload_owner(self, ref: Any) -> Any:
        """The consumer-like whose view registered the upload ``ref``, or None.

        None for a ref no view knows (never registered, or stopped by
        :meth:`_abort_busy_upload`).
        """
        if ref in (getattr(self, "_aborted_uploads", None) or {}):
            return None
        for consumer in self._view_consumers():
            manager = getattr(consumer.view_instance, "_upload_manager", None)
            entries = getattr(manager, "_entries", None)
            if isinstance(entries, dict) and ref in entries:
                return consumer
        # Registered, but the register is still queued on the view's lane.
        pending = (getattr(self, "_pending_uploads", None) or {}).get(ref)
        if pending is not None and pending.view_instance is not None:
            return pending
        return None

    async def _handle_upload_frame_for_view(self, frame: Dict[str, Any]) -> None:
        """Apply a parsed upload frame to the upload manager of the view ``self`` runs.

        Then runs the view's upload hooks the frame calls for (#4312):
        progress, finished, or failed (``too_large``, ``refused``, ``error``,
        ``cancelled``, ``timeout``).
        """
        from .uploads import build_progress_message, upload_failure_reason

        if not self.view_instance or not hasattr(self.view_instance, "_upload_manager"):
            return

        mgr = self.view_instance._upload_manager
        if not mgr:
            return

        ref = frame["ref"]
        # Every frame is checked against the upload's owner (#4175).
        owner = self._upload_owner()

        if mgr.is_overdue(ref):
            # Past its ``timeout=`` (#4118): the timer has not run yet, or
            # could not. The frame is not applied.
            await self._expire_overdue_uploads(mgr)
            return

        # The entry before the frame, and whether it was still live: a hook
        # fires only for what this frame changed (#4312).
        before = mgr._entries.get(ref)
        was_live = before is not None and before.error is None and not before.complete

        if frame["type"] == "chunk":
            # add_chunk() internally dispatches to either the disk-buffer
            # path or (when the upload slot was configured with writer=)
            # the writer's write_chunk() — no disk I/O on the writer path.
            progress = mgr.add_chunk(ref, frame["chunk_index"], frame["data"], owner=owner)
            if progress is not None:
                # Send progress update (throttle to every 10%)
                entry = mgr._entries.get(ref)
                # Each 10% step once: a slow-moving upload (tiny chunks of a
                # large file) or one past its announced size does not repeat
                # a step on every chunk (#4312).
                if entry and entry.next_progress_step():
                    await self.send_json(build_progress_message(ref, progress))
                    config = mgr.get_config(entry.upload_name)
                    if config is not None and config.progress_hook:
                        await self._run_upload_hook(mgr, _UPLOAD_PROGRESS, entry)
            else:
                _real_consumer(self)._forget_upload(ref)
                # Surface error details (writer exception, size-limit, etc.)
                err_entry = mgr._entries.get(ref)
                error_msg = err_entry.error if err_entry and err_entry.error else None
                msg = build_progress_message(ref, 0, "error")
                if error_msg:
                    msg["error"] = error_msg
                await self.send_json(msg)
                if was_live and before is not None and before.error is not None:
                    await self._run_upload_hook(
                        mgr, _UPLOAD_FAILED, before, upload_failure_reason(before)
                    )

        elif frame["type"] == "complete":
            _real_consumer(self)._forget_upload(ref)
            entry = mgr.complete_upload(ref, owner=owner)
            if entry:
                await self.send_json(build_progress_message(ref, 100, "complete"))
                if was_live:
                    await self._run_upload_hook(mgr, _UPLOAD_FINISHED, entry)
            else:
                err_entry = mgr._entries.get(ref)
                error_msg = err_entry.error if err_entry else "Unknown error"
                await self.send_json(
                    {
                        "type": "upload_progress",
                        "ref": ref,
                        "progress": 0,
                        "status": "error",
                        "error": error_msg,
                    }
                )
                if was_live and before is not None and before.error is not None:
                    await self._run_upload_hook(
                        mgr, _UPLOAD_FAILED, before, upload_failure_reason(before)
                    )

        elif frame["type"] == "cancel":
            _real_consumer(self)._forget_upload(ref)
            mgr.cancel_upload(ref, owner=owner)
            await self.send_json(build_progress_message(ref, 0, "cancelled"))
            if was_live and before is not None and ref not in mgr._entries:
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, before, "cancelled")

    async def _run_upload_hook(self, mgr: Any, hook: str, entry: Any, *extra: Any) -> None:
        """Run the view's upload hook ``hook`` for ``entry`` as a turn (#4312).

        The hooks are optional methods on the view: ``handle_upload_started``,
        ``handle_upload_progress`` (opt-in per slot, ``progress_hook=True``),
        ``handle_upload_finished`` and ``handle_upload_failed``. A view that
        defines none pays nothing: no lock, no turn, no render.

        On a socket that hosts several views (or whose view has turns queued),
        the hook is a turn on the view's lane (#3252): queued after the frame
        that called for it, so it runs in order with the view's other frames
        and a slow hook never holds up the receive loop or another view. Called
        from the lane's own running turn, it runs there, before the frames
        queued behind. A socket with one idle view runs it inline, as an event.
        Either way it waits for the render lock as an event does, then runs as
        a ``push``/``upload`` turn that renders and drains, like a server push.
        """
        view = self.view_instance
        if view is None or getattr(view, "_upload_manager", None) is not mgr:
            return
        # A hook is a method the view's class defines.
        if not callable(getattr(type(view), hook, None)):
            return
        lane = getattr(self, "_lane", None)
        if not (lane is not None and lane.running_here()) and (
            _real_consumer(self)._slot_map() or (lane is not None and lane.busy())
        ):
            if lane is None:
                lane = self._lane = ViewLane()
            # Always accepted (a hook is not refused like a frame): an upload
            # calls at most started, eleven progress steps and one ending.
            lane.submit(self._run_queued_upload_hook, (view, hook, entry, extra), size=0)
            return
        await self._render_lock.acquire()
        await self._run_upload_hook_turn(view, hook, entry, extra)

    @owned_diagnostic_scope
    async def _run_queued_upload_hook(self, item: Tuple[Any, str, Any, Tuple[Any, ...]]) -> None:
        """Run an upload hook queued on the view's lane (#4312)."""
        view, hook, entry, extra = item
        if self.view_instance is not view:
            return  # the view was replaced while the hook waited
        await self._render_lock.acquire()
        await self._run_upload_hook_turn(view, hook, entry, extra)

    @_binds_tenant_of(lambda self, view, *args: view)
    @_consumer_turn("push", "upload", releases_lock=True)
    async def _run_upload_hook_turn(
        self, view: Any, hook: str, entry: Any, extra: Tuple[Any, ...]
    ) -> None:
        """Call one upload hook, render and send. Caller holds the lock (#4312).

        Always releases ``_render_lock``. A hook that raises is logged and
        renders nothing; the upload goes on as if the hook were absent. A
        started, progress or finished hook does not run for an upload the view
        has dropped meanwhile (cancelled or consumed by a turn that held the
        lock).
        """
        from .worker_pool import offload_enabled

        try:
            dispatch_work = False
            try:
                if offload_enabled():
                    # ``dispatch`` skipped Channels' per-message DB-connection
                    # check (#3074): run it before the hook touches the DB.
                    from channels.db import aclose_old_connections

                    await aclose_old_connections()
                if self.view_instance is not view:
                    return
                mgr = getattr(view, "_upload_manager", None)
                if hook != _UPLOAD_FAILED and (
                    mgr is None or mgr._entries.get(entry.ref) is not entry
                ):
                    return
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                fn = getattr(view, hook, None)
                if fn is None or not callable(fn):
                    return
                try:
                    await call_hook(fn, entry.upload_name, entry, *extra)
                except Exception as exc:  # noqa: BLE001
                    self._log_view_hook_failure(
                        view,
                        exc,
                        "Upload hook %s raised on %s: %s",
                        hook,
                        view.__class__.__name__,
                        exc,
                        traceback=True,
                    )
                    return
                # start_async work the hook queued runs once the lock is
                # released (#2955).
                dispatch_work = True
                if self.view_instance is not view:
                    return
                from .push import sync_push_scope_groups

                await sync_push_scope_groups(self, view)
                if self.view_instance is not view:
                    return
                if _resolve_skip_render(view):
                    # No frame of its own (#3034); queued side effects still
                    # go out and session writes are stored (#4168).
                    await self._store_no_frame_session_writes(view, "upload")
                    await self._flush_all_pending("push")
                    return
                rendered = await self._render_background(view)
                if rendered is None:
                    return
                await self._send_broadcast_render(rendered)
            finally:
                self._end_explicit_turn(view)
                self._render_lock.release()
                if dispatch_work and self.view_instance is view:
                    await self._dispatch_async_work(event_name=None)
        except Exception as e:  # noqa: BLE001
            self._log_view_hook_failure(
                view, e, "Error in upload hook %s: %s", hook, e, traceback=True
            )

    #: Seconds before a deadline turn the view's full lane refused is tried again.
    _UPLOAD_DEADLINE_RETRY_S = 1.0

    def _arm_upload_deadline(self, mgr: Any, ref: str, delay: Optional[float] = None) -> None:
        """Start the timer that enforces the upload slot's ``timeout=`` (#4118).

        It fires after ``delay`` seconds (default: the time the upload has
        left, on the monotonic clock the loop's timers use) and runs
        :meth:`_upload_deadline_turn` as a turn of the view: on the view's lane
        when it has one in use, and under the view's render lock either way, so
        it never interleaves with a handler (one iterating
        ``consume_uploaded_entries()``, for example). The manager keeps the
        timer and cancels it when the upload ends or the session closes.
        """
        if delay is None:
            delay = mgr.remaining(ref)
            if delay is None:
                return
        loop = asyncio.get_running_loop()
        item = {"mgr": mgr, "ref": ref}

        def _fire() -> None:
            queued = _real_consumer(self)._queue_on_lane(self, "_upload_deadline_turn", item)
            if queued:
                return
            if queued is None:
                # The view's lane is full: try again shortly, not never.
                self._arm_upload_deadline(mgr, ref, self._UPLOAD_DEADLINE_RETRY_S)
                return
            task = loop.create_task(self._upload_deadline_turn(item))
            _UPLOAD_EXPIRY_TASKS.add(task)
            task.add_done_callback(_UPLOAD_EXPIRY_TASKS.discard)

        mgr.set_deadline_handle(ref, loop.call_later(max(delay, 0.0), _fire))

    async def _upload_deadline_turn(self, item: Dict[str, Any]) -> None:
        """An upload's ``timeout=`` timer fired: expire it, or wait the rest.

        A timer can fire a little early (clock resolution), and the upload can
        have been resumed (its clock restarted) since it was armed: an upload
        with time left gets a new timer for that time instead.
        """
        mgr, ref = item["mgr"], item["ref"]
        lock = getattr(self, "_render_lock", None)
        async with lock if lock is not None else contextlib.nullcontext():
            if getattr(self.view_instance, "_upload_manager", None) is not mgr:
                return  # the view was replaced or its uploads cleaned up
            left = mgr.remaining(ref)
            if left is None:
                return  # finished, failed or cancelled meanwhile
            if left > 0:
                self._arm_upload_deadline(mgr, ref, left)
                return
            # The failed hooks are turns of their own: they take the render
            # lock, so they run once this turn has released it.
            expired = await self._expire_overdue_uploads(mgr, run_hooks=False)
        for entry in expired:
            await self._run_upload_hook(mgr, _UPLOAD_FAILED, entry, "timeout")

    async def _expire_overdue_uploads(self, mgr: Any, run_hooks: bool = True) -> List[Any]:
        """Cancel the uploads of ``mgr`` past their ``timeout=`` and tell the
        browser: an ``upload_progress`` with status ``cancelled`` and the
        reason in ``error`` (#4118).

        Returns the expired entries. With ``run_hooks`` (the default) the
        view's ``handle_upload_failed(name, entry, "timeout")`` runs for each
        (#4312); a caller that holds the render lock passes False and runs
        them after releasing it.
        """
        from .uploads import build_progress_message

        if getattr(self.view_instance, "_upload_manager", None) is not mgr:
            return []  # the view was replaced or its uploads cleaned up
        held = dict(mgr._entries)
        expired: List[Any] = []
        for ref, reason in mgr.expire_overdue():
            _real_consumer(self)._forget_upload(ref)
            message = build_progress_message(ref, 0, "cancelled")
            message["error"] = reason
            await self.send_json(message)
            if ref in held:
                expired.append(held[ref])
        if run_hooks:
            for entry in expired:
                await self._run_upload_hook(mgr, _UPLOAD_FAILED, entry, "timeout")
        return expired

    async def close(self, code: Optional[int] = None, reason: Optional[str] = None) -> None:
        """Close the socket and remember it, so later sends are dropped.

        Frames the client queued before our close frame reaches it (e.g. the
        ``mount`` sent immediately after the handshake, when connect() rejects
        with 4403/4429) still get dispatched by Channels; ``_send_frame``
        consults this flag to drop their responses instead of hitting the
        transport, which uvicorn would reject with a RuntimeError.
        """
        self._ws_close_sent = True
        buffer = getattr(self, "_outbound", None)
        if buffer is not None:
            # Frames sent before the close still go first (#3658); a client
            # too slow to take them within the grace period loses them.
            await buffer.flush(_CLOSE_FLUSH_TIMEOUT_S)
        try:
            if reason is None:
                # channels<4.1 close() has no reason parameter.
                await super().close(code)
            else:
                await super().close(code, reason)
        except OSError as exc:
            # The peer closed first (ASGI 2.4 OSError shape; see _send_frame).
            # There is nothing left to close (#3000).
            logger.debug("WebSocket close skipped: peer already closed (%r)", exc)

    def _outbound_buffer(self) -> OutboundBuffer[Tuple[Optional[str], Optional[bytes]]]:
        """This socket's bounded outbound buffer (#3658), made on first use."""
        owner = _real_consumer(self)
        buffer = getattr(owner, "_outbound", None)
        if buffer is None:
            buffer = OutboundBuffer(
                owner._transmit_frame,
                _frame_size,
                owner._on_outbound_overflow,
                outbound_buffer_limit(),
            )
            owner._outbound = buffer
        return buffer

    def _abandon_outbound(self) -> None:
        """Drop the frames still waiting for a socket that is gone (#3658)."""
        buffer = getattr(_real_consumer(self), "_outbound", None)
        if buffer is not None:
            buffer.abandon()

    def _on_outbound_overflow(self, pending: int, limit: int) -> None:
        """The client cannot keep up: close with 1013 so it reconnects (#3658, D12).

        Called by the buffer, which has already dropped its frames. Later sends
        are dropped from here on; the close itself runs as its own task, so the
        sender that hit the bound is not held up by a socket that is not
        reading.
        """
        self._ws_close_sent = True
        logger.warning(
            "WebSocket client is not reading fast enough: %s bytes pending over the "
            "%s-byte outbound limit; closing with %s so it reconnects and resyncs",
            pending,
            limit,
            WS_CLOSE_SLOW_CONSUMER,
        )
        self._slow_consumer_close = asyncio.ensure_future(self._close_slow_consumer())

    async def _close_slow_consumer(self) -> None:
        try:
            await self.close(code=WS_CLOSE_SLOW_CONSUMER)
        except RuntimeError as exc:
            if not _is_send_after_close_error(exc):
                raise
            logger.debug(
                "WebSocket %s close skipped: socket already closed", WS_CLOSE_SLOW_CONSUMER
            )

    async def _send_frame(
        self,
        text_data: Optional[str] = None,
        bytes_data: Optional[bytes] = None,
    ) -> None:
        """Single outbound chokepoint: drop frames once the socket is closed.

        Short-circuits when the connection is known-closed. Otherwise the
        frame goes through the socket's bounded outbound buffer (#3658), whose
        drain task sends the socket's frames in order: on an idle socket this
        call returns once the frame is sent, as before; behind a backlog it
        hands the frame off, and a backlog over
        ``LIVEVIEW_CONFIG["max_outbound_buffer_bytes"]`` closes the socket with
        1013. See :meth:`_transmit_frame` for the send-after-close handling.
        """
        owner = _real_consumer(self)
        if getattr(owner, "_ws_close_sent", False):
            logger.debug("Dropping outbound frame: WebSocket already closed")
            return
        await owner._outbound_buffer().send((text_data, bytes_data))

    async def _transmit_frame(self, frame: Tuple[Optional[str], Optional[bytes]]) -> bool:
        """Hand one frame to the ASGI server; ``False`` once the peer is gone.

        Downgrades the ASGI server's send-after-close rejections to a debug
        log — the client is gone, there is nobody to answer. Two shapes: the
        ``RuntimeError`` after the close handshake (see
        :func:`_is_send_after_close_error`), and the ``OSError`` a send raises
        once the peer has closed (ASGI 2.4; uvicorn's ``ClientDisconnected``,
        #3000). Any other ``RuntimeError`` propagates.
        """
        text_data, bytes_data = frame
        try:
            await self.send(text_data=text_data, bytes_data=bytes_data)
        except RuntimeError as exc:
            if not _is_send_after_close_error(exc):
                raise
            self._ws_close_sent = True
            logger.debug("Dropping outbound frame: WebSocket closed during send (%s)", exc)
            return False
        except OSError as exc:
            # ASGI 2.4: a send on a connection the peer has closed raises a
            # server-specific OSError subclass (uvicorn: ClientDisconnected).
            # It arrives before the app has read ``websocket.disconnect``, so
            # the dispatch loop is still alive; letting it propagate killed
            # that loop and the disconnect was never dispatched (#3000).
            self._ws_close_sent = True
            logger.debug("Dropping outbound frame: peer closed the WebSocket (%r)", exc)
            return False
        return True

    async def send_json(self, data: Dict[str, Any]) -> None:
        """Send JSON message to client with Django type support.

        A manifest equal to the one this connection last sent goes out as its
        digest (#4307). The digest is recorded only after the awaited send, so
        a concurrent sender never elides against bytes not yet on the wire.
        """
        from ._parameter_metadata import elide_sent_manifest

        from .observability.tracing import phase

        with phase("send"):
            data, sent = elide_sent_manifest(self, data)
            await self._send_frame(text_data=json.dumps(data, cls=DjangoJSONEncoder))
        if sent is not None:
            self._parameter_contract_sent = sent

    @staticmethod
    def _clear_template_caches() -> int:
        """
        Clear Django's template loader caches.

        This ensures hot reload picks up template changes by clearing:
        - Template loader caches (cached_property on loaders)
        - Engine-level template caches

        Supports Django's built-in template backends:
        - django.template.backends.django.DjangoTemplates
        - django.template.backends.jinja2.Jinja2 (if installed)

        Returns:
            int: Number of caches cleared successfully
        """
        from django.template import engines

        caches_cleared = 0

        for engine in engines.all():
            if hasattr(engine, "engine"):
                try:
                    # Clear cached templates from loaders
                    if hasattr(engine.engine, "template_loaders"):
                        for loader in engine.engine.template_loaders:
                            if hasattr(loader, "reset"):
                                loader.reset()
                                caches_cleared += 1
                except Exception as e:
                    hotreload_logger.warning(
                        "Could not clear template cache for %s: %s", engine.name, e
                    )

        # The per-template render caches (JIT source, dj-model allowlist).
        from ._render_caches import clear_render_caches

        clear_render_caches()

        hotreload_logger.debug("Cleared %d template caches", caches_cleared)
        return caches_cleared

    async def hotreload(self, event: Dict[str, Any]) -> None:
        """Handle a hot reload broadcast: refresh every view mounted on the socket.

        A reload burst is applied once per socket (``reload_id`` dedup), then
        each view re-renders (:meth:`_hotreload_view`).
        """
        consumers = self._view_consumers()
        hvr_meta = event.get("hvr_meta")
        if hvr_meta and consumers:
            reload_id = hvr_meta.get("reload_id")
            if reload_id and reload_id == self._hvr_last_reload_id:
                # Same reload burst — already handled on this consumer.
                return
            if reload_id:
                self._hvr_last_reload_id = reload_id
        for consumer in consumers or [self]:
            await type(self)._hotreload_view(consumer, event)

    async def _hotreload_view(self, event: Dict[str, Any]) -> None:
        """
        Handle hot reload broadcast messages from channel layer for the view
        ``self`` runs.

        This is called when a file change is detected and a reload message
        is broadcast to the djust_hotreload group.

        Instead of full page reload, we re-render the view and send a VDOM patch.

        Args:
            event: Channel layer event containing 'file' key

        Raises:
            None - All exceptions are caught and trigger full reload fallback
        """
        import time
        from channels.db import database_sync_to_async
        from django.template import TemplateDoesNotExist

        file_path = event.get("file", "unknown")

        # ------------------------------------------------------------------
        # Hot View Replacement (v0.6.1) — optional pre-step
        # ------------------------------------------------------------------
        # When the watcher reloaded a LiveView module, it attaches
        # ``hvr_meta`` to the broadcast event. Try to swap the view
        # instance's ``__class__`` to the new class so subsequent event
        # handlers dispatch to the new code without losing state.
        #
        # Failure modes:
        #   - dedup hit (same reload_id already applied) → silent no-op.
        #   - module not resolvable / classes gone → fall through to the
        #     legacy template-refresh path below.
        #   - compat check rejects the swap → emit full-reload frame and
        #     return (no point re-rendering old state against new slots).
        hvr_meta = event.get("hvr_meta")
        if hvr_meta and self.view_instance:
            from djust.hot_view_replacement import (
                apply_class_swap,
                resolve_reload_pairs,
            )

            class_pairs = resolve_reload_pairs(hvr_meta)
            if class_pairs is not None:
                ok, reason = apply_class_swap(self.view_instance, class_pairs)
                if not ok:
                    hotreload_logger.info(
                        "HVR incompat: %s; falling back to full reload",
                        reason,
                    )
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return
                self._hvr_version += 1
                await self.send_json(
                    {
                        "type": "hvr-applied",
                        "view": getattr(self, "_view_path", ""),
                        "version": self._hvr_version,
                        "file": file_path,
                    }
                )
                # Continue into template-refresh path below so the
                # re-render picks up any template or computed attr
                # changes that also shipped in this burst.

        # If we have an active view, re-render and send patch
        if self.view_instance:
            start_time = time.time()

            try:
                # Clear Django's template cache so we pick up the file changes
                self._clear_template_caches()

                # Force view to reload template by clearing cached template
                if hasattr(self.view_instance, "_template"):
                    delattr(self.view_instance, "_template")

                # Get the new template content
                try:
                    from .sync_turn import sync_step

                    new_template = await database_sync_to_async(
                        sync_step(self.view_instance, "render", self.view_instance.get_template)
                    )()
                except TemplateDoesNotExist as e:
                    hotreload_logger.error("Template not found for hot reload: %s", e)
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Update the RustLiveView with the new template (keeps old VDOM for diffing!)
                if hasattr(self.view_instance, "_rust_view") and self.view_instance._rust_view:
                    hotreload_logger.debug("Updating template in existing RustLiveView")
                    await database_sync_to_async(self.view_instance._rust_view.update_template)(
                        new_template
                    )

                # Re-render the view to get patches (track time). The reloaded
                # code may change handler contracts (HVR swaps classes), so the
                # same operation captures the tree's public contracts (ADR-036).
                from ._background_render import direct_render_contract_fields

                hot_view, hot_runtime = self.view_instance, getattr(self, "_runtime", None)

                def _render_hot() -> Any:
                    rendered = hot_view.render_with_diff()
                    return rendered, direct_render_contract_fields(hot_view, hot_runtime)

                render_start = time.time()
                (html, patches, version), contract_fields = await database_sync_to_async(
                    _render_hot
                )()
                render_time = (time.time() - render_start) * 1000  # Convert to ms

                patch_count = len(patches) if patches else 0
                hotreload_logger.info(
                    "Generated %d patches in %.2fms, version=%d", patch_count, render_time, version
                )

                # Warn if patch generation is slow
                if render_time > 100:
                    hotreload_logger.warning(
                        "Slow patch generation: %.2fms for %s", render_time, file_path
                    )

                # Handle case where no patches are generated, or the reloaded
                # declarations cannot produce valid contracts: reload the page.
                if not patches or contract_fields is None:
                    hotreload_logger.info("No patches generated, sending full reload")
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Parse patches if they're a JSON string
                try:
                    if isinstance(patches, str):
                        patches = fast_json_loads(patches)
                except (json.JSONDecodeError, ValueError) as e:
                    hotreload_logger.error("Failed to parse patches JSON: %s", e)
                    await self.send_json(
                        {
                            "type": "reload",
                            "file": file_path,
                        }
                    )
                    return

                # Send the patches to the client.
                # HIDDEN #1 (#1788): the hotreload patch frame is EXEMPT from the
                # client version *check* (``!data.hotreload`` in
                # ``02-response-handler.js:58``) but it still WRITES
                # ``clientVdomVersion = data.version`` (line 77). So it MUST stamp
                # the consumer counter — otherwise the NEXT normal event would be
                # rejected against a stale client version. The separate
                # ``_hvr_version`` (``hvr-applied`` telemetry frame) is untouched.
                # Render-send: the hotreload frame is exempt from the client
                # version CHECK but it still WRITES clientVdomVersion (#1788,
                # HIDDEN #1), so it advances the client past _recovery_version.
                # Arm recovery so a later request_html serves the post-HVR HTML,
                # not a stale pre-HVR baseline (#1817). ``html`` is the pre-strip
                # render from render_with_diff() above.
                # #2215: allocate the wire version ONLY when the frame will
                # actually be sent.
                #
                # `_send_update` suppresses an empty-patch hot-reload broadcast
                # (#763) and returns early — but Python evaluates
                # `self._next_version_armed(html)` BEFORE the call, so the
                # version was consumed and recovery armed for a frame that never
                # left the socket. An unrelated file change re-renders to zero
                # patches, which is the COMMON case, so this fired on most
                # hot-reload broadcasts.
                #
                # Two consequences, and the second is why this took two years to
                # find. (1) The client's `clientVdomVersion` lags by one, so the
                # next real diff fails its `version - 1` check and costs a
                # `request_html` recovery round-trip — the exact class #1788 and
                # #1817 exist to prevent, reintroduced by argument-evaluation
                # order. (2) It is a SILENT bump: nothing reaches the socket, so
                # the frame log shows nothing and the only evidence is a version
                # that jumped. That is the #2215 signature — "clean mount, stray
                # bump, nothing in the frame log" — and it is why every
                # reproduction attempt that looked for a stray FRAME found
                # nothing.
                if self._hotreload_broadcast_suppressed(patches):
                    hotreload_logger.debug(
                        "Suppressing empty-patch hot-reload broadcast without "
                        "consuming a wire version (unrelated file: %s)",
                        file_path,
                    )
                else:
                    await self._send_update(
                        patches=patches,
                        version=self._next_version_armed(html),
                        hotreload=True,
                        file_path=file_path,
                        **contract_fields,
                    )

                total_time = (time.time() - start_time) * 1000
                hotreload_logger.info(
                    "Sent %d patches for %s (total: %.2fms)", patch_count, file_path, total_time
                )

            except Exception as e:
                # Catch-all for unexpected errors. The re-render runs the
                # view's own get_context_data, so its exception can carry
                # view values: value-free unless details are allowed (ADR-038).
                from ._exposure_diagnostics import log_failure_for

                log_failure_for(
                    hotreload_logger,
                    (self.view_instance,),
                    e,
                    "Error generating patches for %s: %s",
                    file_path,
                    e,
                    traceback=True,
                )
                # Fallback to full reload on error
                await self.send_json(
                    {
                        "type": "reload",
                        "file": file_path,
                    }
                )
        else:
            # No active view, just reload the page
            hotreload_logger.debug("No active view, sending full reload for %s", file_path)
            await self.send_json(
                {
                    "type": "reload",
                    "file": file_path,
                }
            )

    def _get_runtime(self) -> Any:
        """Lazy-construct the shared :class:`ViewRuntime` for this consumer.

        Returns the same runtime instance across calls so per-runtime state
        (e.g., ``view_instance``) survives. Introduced in #1237 for the
        ``url_change`` migration; subsequent PRs will route more WS
        verbs through the runtime.
        """
        if getattr(self, "_runtime", None) is None:
            from .renderers import get_renderer_factory
            from .runtime import WSConsumerTransport, ViewRuntime

            # ADR-019 LVN-I PR-3: handshake selects renderer factory by
            # ``?platform=html|swiftui|compose``. Unknown / missing values
            # return None → runtime defaults to HtmlRenderer at dispatch.
            # ``scope["query_string"]`` is bytes per ASGI spec.
            from urllib.parse import parse_qs

            qs = parse_qs(self.scope.get("query_string", b"").decode("utf-8", errors="ignore"))
            platform_values = qs.get("platform")
            platform = platform_values[0] if platform_values else None
            renderer_factory = get_renderer_factory(platform)

            self._runtime = ViewRuntime(
                WSConsumerTransport(self),
                scope=self.scope,
                rate_limiter=self._rate_limiter,
                renderer_factory=renderer_factory,
            )
        return self._runtime

    #: Inbound frame verbs that ``receive()`` routes through the single
    #: :meth:`ViewRuntime.dispatch_message` chokepoint (#1852) rather than a
    #: bespoke consumer handler. Keeping this as an explicit set lets a
    #: regression test pin exactly which verbs go through the chokepoint, so a
    #: future addition that forgets the routing is caught.
    #:
    #: ``event`` was added in ADR-022 Iter 2 Phase 2.3b (#1907, THE FLIP): the
    #: runtime ``dispatch_event`` is now a functional superset of the deleted
    #: bespoke ``_handle_event_inner`` (Phase 2.3a grew the event_context render
    #: lock + origin + observability, the per-render
    #: ``on_render_emitted`` / ``on_handler_timing`` folds, #1466
    #: state-save, ``dj_activity``, #1777 reauth), so every WS event now flows
    #: through the single chokepoint — the #1646 convergence.
    #:
    #: ``mount`` was added in ADR-022 Iter 3 Phase 3.3b (#1919, THE MOUNT FLIP):
    #: Phases 3.0-3.3a grew ``dispatch_mount`` into a functional superset of the
    #: deleted bespoke ``_mount_page`` body (F22 resolver, ``run_pre_mount_auth``
    #: pre-mount auth+tenant via ``_check_auth``, ``on_mount`` hooks, session +
    #: signed-snapshot restore, post-mount object-perm, ``handle_params``,
    #: the no-arm mount wire version, the sticky_hold pre-mount frame, the
    #: auth verdict→close finalize, the WS post-mount channel-layer wiring + tick +
    #: flags, the 2-queue mount-time drain) via ``WSConsumerTransport`` hooks, so
    #: every WS mount now flows through the single chokepoint — the #1646 mount
    #: convergence COMPLETE. See the routing comment in :meth:`receive`.
    RUNTIME_OWNED_VERBS = frozenset({"url_change", "event", "mount"})

    async def _dispatch_runtime_owned(self, data: Dict[str, Any]) -> None:
        """Route a runtime-owned frame through :meth:`ViewRuntime.dispatch_message`.

        This is the WS-side seam for #1852: the runtime-owned subset of
        ``receive()``'s verbs flows through the SINGLE ``dispatch_message``
        chokepoint so a future security/policy control added there auto-applies
        to the WebSocket transport. The consumer's ``view_instance`` is mirrored
        onto the shared runtime before dispatch (the runtime is the source of
        truth for ``view_instance`` once mount migrated in #1919).

        ``view_instance`` ownership INVERTS for ``mount`` (#1919, Finding B):
        ``url_change`` / ``event`` mirror consumer→runtime, but ``mount`` CREATES
        the view, and ``dispatch_mount`` early-returns when ``runtime.view_instance
        is not None`` (the legacy GET-mount double-fire guard, runtime.py). So for
        a ``mount`` frame we NULL the runtime's view first — otherwise a
        reconnect / re-mount on a runtime that already mounted once would silently
        no-op (the #560-class idempotency landmine, Finding A). The shim path
        (``_mount_page`` / ``handle_live_redirect_mount`` / ``_mount_one``) does
        the same null+readback; this is the wire-frame twin.
        """
        if data.get("type") == "mount":
            # A second mount frame replaces the mounted view: tear it down
            # first, as ``live_redirect`` does (#3245).
            await self._release_before_mount()
        runtime = self._get_runtime()
        if data.get("type") == "mount":
            runtime.view_instance = None
        else:
            runtime.view_instance = self.view_instance
        await runtime.dispatch_message(data)
        # Mount CREATES the view on the runtime (runtime→consumer read-back,
        # Finding B): mirror it back so the consumer's ``view_instance`` (read by
        # disconnect cleanup, request_html recovery, upload/presence handlers, the
        # batch collector, etc.) reflects the freshly-mounted view. On an
        # auth/hook block ``dispatch_mount`` cleared ``runtime.view_instance`` so
        # this reads back ``None`` — matching the bespoke "clear on auth fail".
        if data.get("type") == "mount":
            self.view_instance = runtime.view_instance

    # ------------------------------------------------------------------ #
    # Views on the socket (#3252)
    # ------------------------------------------------------------------ #

    def _slot_map(self) -> Dict[str, "ViewSlot"]:
        """The views mounted beside the page view, keyed by ``target_id``.

        Created on first use: tests build consumers without ``__init__``.
        """
        slots = getattr(self, "_slots", None)
        if slots is None:
            slots = self._slots = {}
        return slots

    def _view_consumers(self) -> List[Any]:
        """The consumer-like of every mounted view, in mount order.

        The consumer itself when the page view is mounted, then the stand-in
        (``SlotConsumer``) of each mounted slot. Code that must act on every
        view of the socket loops over these: each reads and writes its own
        view's state through the same attribute names.
        """
        consumers: List[Any] = []
        if self.view_instance is not None:
            consumers.append(self)
        for slot in list(self._slot_map().values()):
            if slot.facade.view_instance is not None:
                consumers.append(slot.facade)
        return consumers

    def _mounted_views(self) -> List[Any]:
        """Every view mounted on this socket, each once, in mount order."""
        views: List[Any] = []
        for consumer in self._view_consumers():
            view = consumer.view_instance
            if all(view is not v for v in views):
                views.append(view)
        return views

    def _default_consumer(self) -> Any:
        """The view a frame that names no ``target_id`` is for.

        The page view. A socket that only hosts ``mount_batch`` views has none;
        a client that predates ``target_id`` addresses the view it mounted
        last, as it always did.
        """
        if self.view_instance is not None:
            return self
        for slot in reversed(list(self._slot_map().values())):
            if slot.facade.view_instance is not None:
                return slot.facade
        return self

    def _route_consumer(self, data: Dict[str, Any]) -> Optional[Any]:
        """The consumer-like a frame is addressed to, or ``None`` to refuse it.

        A frame names its view with ``target_id``. Naming a view that is not
        mounted (torn down, never mounted, forged) is refused, never answered
        by another view: running an event on the page view because its sibling
        went away would change the wrong view's state.
        """
        if "target_id" not in data or data.get("target_id") is None:
            return self._default_consumer()
        target = data.get("target_id")
        if not valid_target_id(target):
            return None
        slot = self._slot_map().get(target)
        if slot is None or slot.facade.view_instance is None:
            return None
        return slot.facade

    def _consumer_for_view(self, view: Any) -> Optional[Any]:
        """The consumer-like whose mounted view is ``view``."""
        if view is None:
            return None
        for consumer in self._view_consumers():
            if consumer.view_instance is view:
                return consumer
        return None

    def _channel_targets(self, event: Dict[str, Any]) -> List[Any]:
        """The consumer-likes a channel-layer message is for.

        A push, presence event or db_notify reaches the socket once, however
        many of its views joined the group, so the message is routed here. With
        one view mounted it is that view's, as it always was. With several it
        goes to every view that joined the group it was sent to
        (``event["group"]``, stamped by the framework's senders); a message that
        names no group is dropped, because applying a push to the wrong view
        would change the wrong view's state.
        """
        consumers = self._view_consumers()
        if len(consumers) <= 1:
            return consumers
        group = event.get("group")
        if isinstance(group, str) and group:
            from .runtime import view_groups_of

            return [c for c in consumers if group in view_groups_of(c)]
        logger.debug(
            "[djust] channel message without a group dropped: %d views mounted", len(consumers)
        )
        return []

    async def _untrack_presence_of(self, views: List[Any]) -> None:
        """Untrack the presence of every view being torn down (#3250 review M3)."""
        from ._child_lifecycle import untrack_view_presence

        for view in views:
            if hasattr(view, "untrack_presence"):
                await sync_to_async(untrack_view_presence)(view)

    @staticmethod
    def _forget_observed_view(consumer: Any) -> None:
        """Drop one view's observability registry entry (it is weakly held
        anyway, but explicit cleanup avoids a brief stale entry window)."""
        session_id = getattr(consumer, "session_id", None)
        if session_id:
            try:
                from djust.observability.registry import unregister_view

                unregister_view(session_id)
            except Exception:  # noqa: BLE001
                pass  # Observability never blocks shutdown.

    def _defer_presence_untrack(self, views: List[Any]) -> None:
        """Hold the presence of views a mount frame replaces until it has mounted (#3254).

        Presence is one record per mounted view, so the replacement joins the
        room as a second connection of the user while the old view's is still
        there: the user is never absent between the two, and same-room
        navigation neither fires a leave nor drops the peers' count. The rest
        of the old view's teardown (groups, tick, waiters, uploads) is not
        deferred. ``receive`` untracks these when the frame is done, and the
        disconnect does if the socket dies first.
        """
        pending = getattr(self, "_deferred_presence_untrack", None) or []
        pending.extend(v for v in views if getattr(v, "_presence_tracked", False))
        self._deferred_presence_untrack = pending

    async def _flush_deferred_presence_untrack(self) -> None:
        """Untrack the deferred views one by one (#3254).

        A view leaves the queue only once it is untracked, so a cancellation
        partway through puts the rest (and the view in flight, whose untrack is
        idempotent) back for the disconnect to take instead of dropping them.
        """
        pending = self._take_deferred_presence_untrack()
        try:
            while pending:
                await self._untrack_presence_of([pending[0]])
                pending.pop(0)
        finally:
            if pending:
                self._deferred_presence_untrack = [
                    *pending,
                    *(getattr(self, "_deferred_presence_untrack", None) or []),
                ]

    def _take_deferred_presence_untrack(self) -> List[Any]:
        """The views whose presence is waiting to be untracked, forgotten here (#3254)."""
        pending = getattr(self, "_deferred_presence_untrack", None) or []
        self._deferred_presence_untrack = []
        return pending

    async def _leave_view_groups(self, consumer: Any) -> None:
        """Leave every channel-layer group one view of the socket joined (disconnect).

        Its server-push view group, its presence groups, its scoped-push and
        presence-scope groups and its ``db_notify`` groups. ``consumer`` is the
        consumer itself (the page view) or a slot's stand-in.
        """
        # Leave per-view channel group
        if consumer._view_group:
            await self.channel_layer.group_discard(consumer._view_group, self.channel_name)

        # Leave every presence group the mounts joined (#3202)
        from .presence import leave_presence_groups

        await leave_presence_groups(consumer)

        # Leave the scoped server-push groups of the view's push_scope (#3004)
        from .push import leave_push_scope_groups

        await leave_push_scope_groups(consumer)

        # Leave the tab's state flush groups (#4164 item 1).
        for group in list(getattr(consumer, "_djust_state_flush_groups", None) or ()):
            try:
                await self.channel_layer.group_discard(group, self.channel_name)
            except Exception:  # noqa: BLE001
                logger.warning("Error leaving a state flush group")
        if getattr(consumer, "_djust_state_flush_groups", None):
            consumer._djust_state_flush_groups = set()

        # Leave db_notify groups registered by NotificationMixin.listen()
        db_notify_channels = getattr(consumer, "_db_notify_channels", None)
        if db_notify_channels:
            for ch in list(db_notify_channels):
                try:
                    await self.channel_layer.group_discard(
                        f"djust_db_notify_{ch}", self.channel_name
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning("Error leaving db_notify group for %s: %s", ch, e)

    async def _release_before_mount(self) -> None:
        """Make room for a page ``mount`` (one with no ``target_id``) (#3245).

        A page mount replaces the views mounted on the socket, as
        ``live_redirect`` does: they are torn down first. A view mounted with a
        ``target_id`` is added beside the others instead (``_mount_slot``).
        """
        if self._view_consumers():
            await self._release_mounted_views(reason="view_replaced")

    async def _release_consumer_view(
        self,
        consumer: Any,
        *,
        reason: str,
        navigation: bool,
        keep: Optional[Dict[str, Any]] = None,
        defer_presence: bool = False,
    ) -> None:
        """Tear down the view one consumer-like runs (the page view or a slot).

        Leaves the channel groups the view joined (view, presence,
        presence-scope, db_notify, scoped push), untracks its presence, stops
        its tick task, drops the pushes deferred for it (#3001), and releases
        the view (``release_root_view``: waiters, embedded children, uploads,
        live handles; #3244). ``keep`` holds the sticky children a
        ``live_redirect`` preserves: they are removed from the view's registry
        first, so they survive with their waiters and background work.

        With ``defer_presence`` (a view a mount replaces), its presence is
        untracked after the replacement mounts, not here (#3254;
        ``_defer_presence_untrack``). A view that goes with nothing replacing it
        (an unmount, a refusal) is untracked at once.
        """
        from ._child_lifecycle import arelease_root_view, fire_view_disconnected
        from .presence import PresenceManager
        from .runtime import leave_consumer_view_groups

        view = consumer.view_instance
        # Turns queued for this view run before it goes (#3252).
        lane = getattr(consumer, "_lane", None)
        if lane is not None:
            await lane.quiesce()
        # What its last turns changed is saved before it goes (a deferred save,
        # ``_save_policy``): Back to it restores that from the store.
        await _flush_states_of([consumer], reason="navigation")
        self._forget_uploads_of(consumer)
        await leave_consumer_view_groups(consumer)
        # Presence waits for the replacement mount (#3254): see
        # ``_defer_presence_untrack``. Not for a backend with one record per
        # user (the old contract): there the replacement's join and this
        # view's leave address the same record, so the order stays leave, mount.
        if view is not None and getattr(view, "_presence_tracked", False):
            if defer_presence and await sync_to_async(PresenceManager.per_connection)():
                self._defer_presence_untrack([view])
            else:
                await self._untrack_presence_of([view])

        task = consumer._tick_task
        if task:
            # A view refused during its own tick ends that tick's task here:
            # cancelling the task that is running this would cancel the rest
            # of the teardown. The loop stops on its own, the view being gone.
            if task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass  # Expected when cancelling a running tick task
            consumer._tick_task = None

        # Pushes deferred for the old view must not reach the new one (#3001).
        if view is not None:
            consumer._cancel_own_deferred_pushes()

        if view is not None:
            # Drop the kept sticky children from the old view's registry first,
            # WITHOUT ``_unregister_child`` (which would tear them down): they
            # survive this navigation and keep running on their stash refs.
            # A child may be registered under its auto-generated view_id OR
            # under its sticky_id, so it is found by identity.
            registry = getattr(view, "_child_views", None)
            if keep and type(registry) is dict:
                for sticky_child in keep.values():
                    for vid, c in list(registry.items()):
                        if c is sticky_child:
                            registry.pop(vid, None)
                            break
            # The view's ``disconnected()`` hook (#3007): its live mount ends
            # here whether the socket closes or the view is replaced.
            try:
                await fire_view_disconnected(view)
            finally:
                await arelease_root_view(view, navigation=navigation, reason=reason)

        consumer.view_instance = None
        # (#1919, Finding A) Null the shared runtime's view too BEFORE the
        # re-mount. ``_mount_page`` also nulls it, but doing it
        # here keeps the teardown self-consistent: a re-mount on this connection
        # must never be no-op'd by ``dispatch_mount``'s idempotency early-return —
        # this is the live_redirect re-mount landmine the Finding-A net guards.
        runtime = getattr(consumer, "_runtime", None)
        if runtime is not None:
            runtime.view_instance = None

    async def _release_mounted_views(
        self, *, reason: str, keep: Optional[Dict[str, Any]] = None
    ) -> None:
        """Tear down every view mounted on this socket before it is replaced.

        The teardown ``live_redirect`` always did, shared with a page ``mount``
        frame (#3245): the page view and every slot go, each as
        :meth:`_release_consumer_view` describes. ``keep`` is the page view's
        preserved sticky children.
        """
        slots = list(self._slot_map().values())
        self._slot_map().clear()
        await self._release_consumer_view(
            self, reason=reason, navigation=True, keep=keep, defer_presence=True
        )
        for slot in slots:
            slot.closing = True
            await self._release_consumer_view(
                slot.facade, reason=reason, navigation=True, defer_presence=True
            )
        self._cancel_deferred_pushes()

    async def _release_slot(
        self, slot: "ViewSlot", *, reason: str, navigation: bool = False
    ) -> None:
        """Tear down one slot's view and leave the others live."""
        if self._slot_map().get(slot.target_id) is slot:
            del self._slot_map()[slot.target_id]
        slot.closing = True
        self._forget_observed_view(slot.facade)
        await self._release_consumer_view(
            slot.facade, reason=reason, navigation=navigation, defer_presence=navigation
        )

    async def handle_live_redirect_mount(self, data: Dict[str, Any]) -> None:
        """
        Handle mounting a new view via live_redirect (no WS reconnect).

        The client sends this after receiving a live_redirect navigation command.
        We unmount the current view and mount the new one on the same connection.

        Sticky LiveViews (Phase B):

        * Before teardown, stage the old view's sticky children via
          :meth:`LiveView._preserve_sticky_children`, passing a
          reconstructed request for the new URL so auth is re-checked
          against the new posture. Survivors are stashed on
          ``self._sticky_preserved`` — they hold strong references to
          the sticky ``LiveView`` instances so the normal old-view
          cleanup doesn't GC them.
        * After the new view mounts + renders, scan the rendered HTML
          for ``[dj-sticky-slot="<id>"]`` markers. For each match, call
          ``new_parent._register_child(id, child)`` to transplant the
          preserved instance onto the new parent. Unmatched survivors
          get ``_on_sticky_unmount()`` called and are discarded.
        * Emit a ``sticky_hold`` frame BEFORE the ``mount`` frame listing
          the final survivor ids, so the client reconciles its
          stickyStash against an authoritative list.
        """
        # Reset auto-reattach tracker (ADR-014): a redirect mount starts
        # a fresh template render; any IDs the tag claims should be tracked
        # against this navigation only.
        from ._child_lifecycle import discard_sticky_child

        self._sticky_auto_reattached = set()
        # Reuse _mount_page — it already handles everything
        # But first, stage the old view's sticky children (Phase B).
        old_view = self.view_instance
        sticky_preserved: Dict[str, Any] = {}
        if old_view is not None and hasattr(old_view, "_preserve_sticky_children"):
            try:
                new_request = self._build_live_redirect_request(data)
                if new_request is None:
                    # URL resolution failed — treat as "auth cannot be
                    # re-checked" and drop every staged sticky by calling
                    # their unmount hooks. Better to unmount than to
                    # retain a sticky whose auth posture we can't
                    # validate against the new URL.
                    for _vid, child in list(
                        old_view._get_all_child_views().items()
                        if hasattr(old_view, "_get_all_child_views")
                        else []
                    ):
                        if getattr(child, "sticky", False) is True:
                            discard_sticky_child(child)
                    sticky_preserved = {}
                else:
                    # #3212: re-check as the user the explicit mount will run as.
                    await self._rederive_live_redirect_user(new_request, data)
                    # #2998: sticky children are re-stamped with this request;
                    # bind the browser's CSRF cookie, as _build_request does.
                    from .security.csrf import abind_csrf_cookie

                    await abind_csrf_cookie(new_request, getattr(self, "scope", None))
                    sticky_preserved = await sync_to_async(old_view._preserve_sticky_children)(
                        new_request
                    )
            except Exception:  # noqa: BLE001 — defensive: never break redirect
                logger.exception("sticky children staging failed; proceeding without preservation")
                sticky_preserved = {}
        # Stash on the consumer for post-mount reattachment.
        self._sticky_preserved = sticky_preserved

        # Tear the old view down: its groups, tick and deferred pushes, and
        # the view itself with every child that is not kept sticky (#3244).
        await self._release_mounted_views(reason="view_navigation", keep=sticky_preserved)

        # Parse state_snapshot if the client sent one so it can be forwarded
        # to _mount_page for back-nav state restoration. The mount restores
        # it only for an explicit view's ``persist="client"`` fields, after
        # verifying the token.
        state_snapshot = data.get("state_snapshot")
        if state_snapshot is not None and not isinstance(state_snapshot, dict):
            # Malformed payload — ignore and proceed with fresh mount.
            logger.warning("state_snapshot payload is not a dict for live_redirect_mount; ignoring")
            state_snapshot = None

        # Now mount the new view using the standard mount flow. We pass
        # ``sticky_preserved`` so ``_mount_page`` can emit the
        # ``sticky_hold`` frame BEFORE its ``mount`` frame — ordering
        # is load-bearing (see Fix #1 / issue tag). ``_mount_page``
        # mutates ``self._sticky_preserved`` to the final survivor set
        # after the slot scan; if it raises mid-flight we drain any
        # staged children so their background tasks don't leak.
        #
        # #1647: trust the DESTINATION URL over the client-supplied `view`.
        # The client's resolveViewPath() falls back to the current container's
        # dj-view (the SOURCE view) when its route map is empty — which is the
        # default for apps using plain Django path() URLconfs (no
        # live_session()). Mounting the source class against the new URL's
        # request raises. Resolve the target view server-side from the URL; only
        # override when it maps to a djust LiveView, so the live_session
        # route-map path (client resolved correctly) is unaffected.
        #
        # NOT for back-navigation: a `state_snapshot` carries the authoritative
        # `view_slug` for the restored view, and its `url` may be generic (e.g.
        # "/") and resolve to an unrelated view. Skip the URL-override whenever a
        # snapshot is present so back-nav restores the snapshot's view, not
        # whatever the URL happens to map to.
        resolved_view = self._live_redirect_url_view(data)
        if resolved_view and resolved_view != data.get("view"):
            logger.debug(
                "live_redirect_mount: server-resolved target view %s from URL %s (client sent %s)",
                resolved_view,
                sanitize_for_log(data.get("url", "")),
                sanitize_for_log(str(data.get("view"))),
            )
            data = {**data, "view": resolved_view}
        # #3036: ask the runtime to record the destination's document <title>.
        self._live_redirect_mounting = True
        try:
            try:
                await self._mount_page(
                    data,
                    sticky_preserved=sticky_preserved,
                    state_snapshot=state_snapshot,
                )
            finally:
                self._live_redirect_mounting = False
            if self.view_instance is None and self._sticky_preserved:
                # The destination did not mount (refused, or its render
                # failed and was answered with an error frame): no page owns
                # the staged children, so no later mount may pick them up.
                for child in list(self._sticky_preserved.values()):
                    discard_sticky_child(child)
                self._sticky_preserved = {}
            self._queue_destination_title(
                getattr(getattr(self, "_runtime", None), "mount_document_title", None)
            )
            # Anything the new view's ``mount()`` queued for the client has to
            # go out here. On an HTTP load the document carries the title and
            # meta tags, so nothing queued at mount ever needed sending; a
            # redirect mount has no document render, so without this flush a
            # view that sets ``self.page_title`` in ``mount()`` leaves the tab
            # showing the page the reader navigated away from.
            await self._flush_all_pending("mount")
        except Exception:
            # Drain any staged stickys so their async tasks / groups
            # clean up. Without this, a render/auth failure on the NEW
            # view would leave preserved sticky instances alive on the
            # consumer with background work still running on a
            # "zombie" instance whose parent is gone.
            for child in list(self._sticky_preserved.values()):
                discard_sticky_child(child)
            self._sticky_preserved = {}
            raise

    def _queue_destination_title(self, title: Optional[str]) -> None:
        """Queue the destination page's ``<title>`` after a live redirect (#3036).

        Live navigation swaps only the ``dj-root``, so the tab kept the
        previous page's title unless the new view set ``page_title``. When the
        view queued no title of its own, queue the one its rendered document
        carries (``{% block title %}``) as an ordinary ``page_metadata`` title
        command; ``_flush_all_pending`` sends it. A view's own ``page_title``
        always wins.
        """
        from .runtime import _queued_title

        view = self.view_instance
        if not title or view is None or _queued_title(view):
            return
        enqueue = getattr(view, "_enqueue", None)
        if callable(enqueue):
            enqueue("page_metadata", {"action": "title", "value": title})

    def _resolve_view_path_from_url(self, url: str) -> Optional[str]:
        """Resolve a ``live_redirect`` destination URL to its djust LiveView
        dotted path, server-side, via Django's URL resolver (#1647).

        Returns the ``module.QualName`` of the view class wired to ``url`` in the
        URLconf when (and only when) it is a :class:`djust.LiveView` subclass.
        Returns ``None`` when the URL doesn't resolve, or maps to a non-LiveView
        (e.g. a plain Django view) — the caller then keeps the client-supplied
        ``view`` (preserving the ``live_session`` route-map path, where the
        client already resolved the target correctly).
        """
        if not url:
            return None
        from urllib.parse import unquote

        from django.urls import Resolver404, resolve

        from .live_view import LiveView

        try:
            # Decoded, like the other two `resolve()` call sites that take a
            # client-supplied URL — see `_resolve_url_kwargs` (runtime.py).
            match = resolve(unquote(url))
        except Resolver404:
            return None
        except Exception:  # noqa: BLE001 — never let URL resolution break mount
            logger.debug("live_redirect view resolution raised for %s", sanitize_for_log(url))
            return None
        # View.as_view() stamps the class onto the returned callable.
        view_class = getattr(match.func, "view_class", None)
        if not (isinstance(view_class, type) and issubclass(view_class, LiveView)):
            return None
        return f"{view_class.__module__}.{view_class.__qualname__}"

    def _build_live_redirect_request(self, data: Dict[str, Any]) -> Any:
        """Reconstruct a minimal Django request for the live_redirect target.

        Used to re-check sticky children's auth against the destination
        URL. Mirrors the request-construction block inside
        :meth:`_mount_page` — session + user come from the WS scope,
        path from the client message. Kept as a distinct helper so the
        sticky staging step can run BEFORE _mount_page destroys the
        old view.

        Returns ``None`` when the destination URL fails to resolve (no
        matching URL pattern) — sticky views whose ``check_permissions``
        relies on ``request.resolver_match.kwargs`` would otherwise
        ``AttributeError`` or silently pass using stale data from the
        old request. The caller treats a ``None`` return as "staging
        impossible, unmount all staged stickys".
        """
        from urllib.parse import unquote

        from django.test import RequestFactory
        from django.urls import resolve, Resolver404

        factory = RequestFactory()
        # The client-supplied URL is attacker-controlled — validate it against
        # path traversal / CRLF / absolute-URL injection before it reaches
        # RequestFactory.get(), resolve(), and the log statements below (#1819).
        page_url = _validate_mount_url(data.get("url", "/"))
        request = factory.get(page_url)
        # Session — same source as _mount_page.
        from .utils import build_session_for_request, presented_session_key

        # The presented key, as the runtime's twin reads it (#4102).
        session_key = presented_session_key(getattr(self, "scope", None))
        # Honours settings.SESSION_ENGINE (#2210) — see the note at the twin
        # site in runtime.py. Both go through one helper so they cannot drift.
        session = build_session_for_request(session_key)
        if session is not None:
            request.session = session
        # User — Channels scope user is a LazyObject; assign directly.
        if hasattr(self, "scope") and "user" in self.scope:
            request.user = self.scope["user"]
        # Resolve the destination URL so ``request.resolver_match`` is
        # populated. Sticky views using ``check_permissions(request)``
        # may reference ``request.resolver_match.kwargs`` (e.g.
        # permissions keyed by the PK from the NEW URL). Without this,
        # they'd either ``AttributeError`` or read stale data from the
        # old request.
        try:
            # `unquote` for the same reason as `_resolve_url_kwargs`
            # (runtime.py): `resolve` expects an already-decoded path, and this
            # one is a browser-supplied URL. An encoded segment would hand
            # `check_permissions` a mangled kwarg — and these kwargs are what a
            # sticky view's object-level check reads, so the failure mode is an
            # authorization decision made against the wrong identifier.
            request.resolver_match = resolve(unquote(page_url))
        except Resolver404:
            logger.warning(
                "resolve() failed for live_redirect URL %s; sticky auth cannot be re-checked",
                sanitize_for_log(page_url),
            )
            return None
        return request

    def _live_redirect_url_view(self, data: Dict[str, Any]) -> Optional[str]:
        """The view path the URL overrides the client's ``view`` with, if any.

        The single rule both the mount and the sticky re-check use (#3229):
        no override when a ``state_snapshot`` is present (back-navigation
        restores the snapshot's view), otherwise the LiveView the URL maps to.
        """
        if data.get("state_snapshot"):
            return None
        return self._resolve_view_path_from_url(data.get("url", ""))

    async def _rederive_live_redirect_user(self, request: Any, data: Dict[str, Any]) -> None:
        """Give the sticky re-check the user the new mount will run as (#3212).

        ``_build_live_redirect_request`` takes the connect-time
        ``scope["user"]``. A mount whose session has vanished runs as
        anonymous under a replacement session instead
        (``establish_mount_session``, #3201), so the re-check does the same,
        through the same helper and the runtime's replacement map: the
        redirect's mount then reuses that replacement rather than creating
        another. A live session keeps its user. Every view the redirect can
        mount is explicit, so this does not depend on the target class
        (``data``, the redirect frame, is not read).
        """
        from ._exposure_auth import establish_mount_session

        runtime = getattr(self, "_runtime", None)
        if request is None or runtime is None:
            return
        presented = getattr(getattr(request, "session", None), "session_key", None)
        replacement = await sync_to_async(establish_mount_session)(
            request, runtime._replacement_sessions.get(presented or ""), ephemeral=True
        )
        if replacement and presented:
            runtime._replacement_sessions[presented] = replacement

    async def handle_presence_heartbeat(self, data: Dict[str, Any]) -> None:
        """Refresh presence on a client ``ping`` (the ping is the heartbeat).

        Refreshes the presence connection of every view mounted on the socket,
        or of the one view the frame names with ``target_id`` (#3254, #3252):
        each is its own connection with its own timeout, so a view mounted
        beside the page view is kept alive too.
        """
        if data.get("target_id") is not None:
            consumer = self._route_consumer(data)
            views = [consumer.view_instance] if consumer is not None else []
        else:
            views = self._mounted_views()
        from .sync_turn import sync_step

        for view in views:
            if not hasattr(view, "update_presence_heartbeat"):
                continue
            try:
                await sync_to_async(sync_step(view, "hook", view.update_presence_heartbeat))()
            except Exception as e:
                self._log_view_hook_failure(view, e, "Error updating presence heartbeat: %s", e)

    def _log_view_hook_failure(
        self,
        view: Any,
        exc: BaseException,
        msg: str,
        *args: Any,
        level: str = "error",
        traceback: bool = False,
    ) -> None:
        """Log a failed application hook, value-free unless details are allowed (ADR-038).

        Consumer hooks run outside a runtime turn, so no diagnostic scope is
        open. This opens one, restricts it to the view the hook ran on and to
        the current owner — either restricts, neither grants — and logs through
        :func:`log_failure`, which keeps the call site's message, level and
        traceback wherever details are allowed.
        """
        from ._exposure_diagnostics import log_failure_for

        log_failure_for(
            logger, (view, self.view_instance), exc, msg, *args, level=level, traceback=traceback
        )

    def _has_live_sticky_children(self) -> bool:
        """True if the parent view currently holds at least one registered
        sticky child (a ``{% live_render sticky=True %}`` embed).

        Used by :meth:`handle_request_html` to decide whether the cached
        ``_recovery_html`` is trustworthy. The cached snapshot is taken on the
        last PARENT render-send (mount / parent event); embedded-child events
        deliberately do NOT re-arm it (they send a scoped ``embedded_update``,
        not a full parent render). So after a child interaction the cached HTML
        holds an OLD child state — replaying it would reset the sticky child to
        that stale state (#1813). For pages WITH live sticky children we
        re-render the parent FRESH at recovery time instead; the (b1)
        live-instance-reuse hatch in ``live_tags.py`` makes that re-render
        faithful to the child's current state.
        """
        view = self.view_instance
        if view is None:
            return False
        get_all = getattr(view, "_get_all_child_views", None)
        if not callable(get_all):
            return False
        try:
            children = get_all()
        except Exception:  # noqa: BLE001 — defensive: never break recovery
            return False
        return any(getattr(child, "sticky_id", None) for child in children.values())

    async def handle_request_html(self, data: Dict[str, Any]) -> None:
        """Serialize recovery with other renders and reject a replaced owner.

        A ``render``/``recovery`` turn (ADR-044): it can re-render the view.
        """
        await self._request_html_turn(self.view_instance, data)

    @_consumer_turn("render", "recovery", locked=False)
    async def _request_html_turn(self, view: Any, data: Dict[str, Any]) -> None:
        async with self._render_lock:
            owner = getattr(self, "_recovery_owner", None)
            if self.view_instance is not view or (owner is not None and owner() is not view):
                await self.send_error("Recovery owner changed. Reload the page.", recoverable=False)
                return
            # A recovery render re-renders the view: authorized every turn.
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                with _tenant_context(getattr(view, "_tenant", None)):
                    await self._handle_request_html_locked(data)
            finally:
                self._end_explicit_turn(view)

    async def _handle_request_html_locked(self, data: Dict[str, Any]) -> None:
        """
        Handle client request for full HTML when VDOM patches fail.

        The client sends {"type": "request_html"} when applyPatches() returns
        false (e.g., due to {% if %} blocks shifting DOM structure). Server
        responds with the last rendered HTML for client-side DOM morphing.

        #1813 (b2)(ii): when the parent has live sticky children, the cached
        ``_recovery_html`` may be stale (it is NOT re-armed on embedded-child
        events, which send scoped ``embedded_update`` frames rather than a full
        parent render). Replaying it would reset the sticky child to mount /
        pre-interaction state — the data-loss bug. For such pages we re-render
        the parent FRESH here; the (b1) live-instance-reuse hatch in
        ``live_tags.py`` makes the fresh render faithful to the live child's
        current state. Recovery is rare and child events frequent, so paying
        the re-render cost on recovery (not on every child event) is also the
        lowest-overhead choice. Non-sticky pages keep the cached-replay path
        unchanged.
        """
        if not self.view_instance:
            await self.send_error("View not mounted")
            return
        # Non-None handle for the nested render closure below (mypy doesn't carry
        # the guard's narrowing into the closure; the view is mounted here).
        view = self.view_instance

        # The html_recovery frame carries the CONSUMER version of the frame it
        # replaces (#1788): the client sets ``clientVdomVersion = data.version``
        # directly on html_recovery (``static/djust/src/03-websocket.js:727``),
        # so it MUST equal ``_recovery_version`` (captured by _arm_recovery from
        # _last_sent_version). The fresh re-render below produces a NEW Rust
        # version which is DISCARDED for the wire — sending it would desync the
        # client against the consumer counter.
        version = getattr(self, "_recovery_version", 0)
        packed = getattr(self, "_recovery_contracts", None)
        contracts: Optional[str] = (
            zlib.decompress(packed).decode("utf-8") if packed is not None else None
        )
        runtime = getattr(self, "_runtime", None)

        def contract_snapshot() -> Optional[str]:
            from ._parameter_metadata import parameter_contract_manifest

            manifest = parameter_contract_manifest(view)
            if manifest is not None or getattr(runtime, "_parameter_contracts_active", False):
                path = getattr(runtime, "_parameter_contract_view", None)
                if not isinstance(path, str) or not path:
                    raise ValueError("Recovery contract owner unavailable")
                return json.dumps(
                    {"parameter_contracts": manifest, "parameter_contract_view": path}
                )
            return None

        if self._has_live_sticky_children():
            # Re-render the parent fresh so the recovery HTML reflects the live
            # sticky child's CURRENT state (#1813). Mirrors the sync/render
            # sequence used by the async-result path (sync state to Rust, then
            # render_with_diff for the full raw HTML). The fresh Rust version is
            # DISCARDED (#1788) — only the HTML is taken; ``version`` stays the
            # consumer-owned ``_recovery_version``.
            def _sync_and_diff() -> Any:
                if hasattr(view, "_sync_state_to_rust"):
                    view._sync_state_to_rust()
                return view.render_with_diff()

            def _sync_and_render() -> Any:
                from .sync_turn import run_sync_step

                # One render step for the pair (#4276): the two methods' own
                # render steps nest in it.
                fresh_html, _patches, _fresh_version = run_sync_step(view, "render", _sync_and_diff)
                return fresh_html, contract_snapshot()

            try:
                render_task = asyncio.create_task(sync_to_async(_sync_and_render)())
                try:
                    html, contracts = await asyncio.shield(render_task)
                except asyncio.CancelledError:
                    # Cancelling sync_to_async cannot stop its worker thread.
                    # Keep the render lock until that worker has settled, but
                    # never send its result after cancellation.
                    while not render_task.done():
                        try:
                            await asyncio.shield(render_task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not render_task.cancelled():
                        render_task.exception()
                    raise
            except Exception:  # noqa: BLE001 — fall back to cached snapshot
                logger.warning(
                    "[djust] request_html fresh re-render failed; falling back "
                    "to cached recovery HTML"
                )
                html = getattr(self, "_recovery_html", None)
        else:
            html = getattr(self, "_recovery_html", None)
            deferred = getattr(self, "_recovery_deferred", None)
            if not html and deferred is not None:
                html = await self._deferred_recovery_html(view, deferred)

        if not html:
            await self.send_error(
                "Recovery HTML unavailable — the server may have restarted. "
                "A page reload will fix this.",
                recoverable=False,
            )
            return

        if contracts is None:
            # Discovery here only decides whether recovery is safe. A current
            # declaration must NEVER be attached to older cached HTML.
            try:
                missing_contracts = await sync_to_async(contract_snapshot)() is not None
            except Exception:
                missing_contracts = True
            if missing_contracts:
                await self.send_error(
                    "Recovery parameter contracts unavailable. Reload the page.",
                    recoverable=False,
                )
                return

        html = await sync_to_async(self.view_instance._strip_comments_and_whitespace)(html)
        html_content = await sync_to_async(self.view_instance._extract_liveview_content)(html)

        if contracts is not None and runtime is not None:
            # Recovery can be the first frame advertising a newly strict owner.
            # Subsequent legacy renders must explicitly clear that snapshot.
            runtime._parameter_contracts_active = True

        # Clear recovery state (one-time use)
        self._recovery_html = None
        self._recovery_deferred = None
        self._recovery_contracts = None
        self._recovery_owner = None

        await self.send_json(
            {
                "type": "html_recovery",
                "html": html_content,
                "version": version,
                **(json.loads(contracts) if contracts is not None else {}),
            }
        )

    async def _deferred_recovery_html(self, view: Any, version: int) -> Optional[str]:
        """The page an event turn left unserialized (``_deferred_html``): the
        tree committed at Rust ``version``, or, when a later render that armed
        nothing (a scoped child update) moved the view on, a fresh render of
        the view as it is now. ``None`` when neither can be had."""

        from .sync_turn import sync_step

        def serialize() -> Optional[str]:
            found = view._rust_view.committed_html(version)
            if found is not None:
                return str(found)
            if hasattr(view, "_sync_state_to_rust"):
                view._sync_state_to_rust()
            fresh_html, _patches, _version = view.render_with_diff()
            return fresh_html or None

        try:
            return await sync_to_async(sync_step(view, "render", serialize))()
        except Exception:  # noqa: BLE001 — the caller answers "unavailable"
            logger.warning("[djust] request_html could not serialize the deferred page")
            return None

    async def presence_event(self, event: Dict[str, Any]) -> None:
        """
        Handle presence-related events from the channel layer.

        These events are broadcasted to all users in a presence group. They are
        forwarded only while this connection has a mounted view; with none (the
        mount was refused or never happened) the event is dropped. With several
        views mounted, it is forwarded for each that joined the group (#3252).
        """
        for consumer in self._channel_targets(event):
            # The presence payload is data the viewer may no longer be entitled
            # to: each delivery is a ``push``/``presence`` turn (ADR-044) for THE
            # VIEW THAT RECEIVES THE FRAME (the page view or a slot's stand-in),
            # authorized against the stored session (throttled, see
            # ``_authorize_presence_turn``) and gated by app middleware.
            await consumer._deliver_presence_event(consumer.view_instance, event)

    @_consumer_turn("push", "presence", locked=False)
    async def _deliver_presence_event(self, view: Any, event: Dict[str, Any]) -> None:
        """Send one presence frame to this view's client (a ``push`` turn)."""
        if self.view_instance is not view:
            return
        if not await self._authorize_presence_turn(view):
            return
        await self.send_json(
            {
                "type": "presence_event",
                "event": event.get("event", ""),
                "payload": event.get("payload", {}),
            }
        )

    async def djust_state_flush(self, event: Dict[str, Any]) -> None:
        """A reconnect of a tab this socket holds unsaved state for asks for it
        to be saved now (#4164 item 1, :mod:`djust._state_flush_request`)."""
        runtime = getattr(self, "_runtime", None)
        answer = getattr(runtime, "answer_flush_request", None)
        if not callable(answer):
            return
        # Not awaited here: Channels dispatches this socket's messages one at a
        # time, and the flush waits for the turn locks and the save.
        task = asyncio.ensure_future(answer())
        answers: Set["asyncio.Future[Any]"] = getattr(self, "_djust_flush_answers", None) or set()
        self._djust_flush_answers = answers
        answers.add(task)
        task.add_done_callback(answers.discard)
        task.add_done_callback(_log_flush_answer_failure)

    async def server_push(self, event: Dict[str, Any]) -> None:
        """
        Handle a server-push message from the channel layer.

        Called when external code (Celery tasks, management commands, etc.)
        sends an update via push_to_view(). The push is applied to the views
        that joined the group it was sent to (#3252): the view of that path
        among those mounted on the socket, each in its own turn.
        """
        for consumer in self._channel_targets(event):
            await type(self)._server_push_to_view(consumer, event)

    async def _server_push_to_view(self, event: Dict[str, Any]) -> None:
        """
        Apply a server-push message to the view ``self`` runs (the consumer's
        page view, or a slot through its stand-in).

        Event sequencing: acquires _render_lock to serialize with tick and
        event handlers. Yields to user events: a push that finds the session
        busy (a user event or background result in progress, or the lock held
        past 0.1 s) is deferred, not dropped, and replayed in order once the
        lock frees (#3001). Before #3001 it was dropped, so the last push of a
        change could leave a viewer on stale state indefinitely.
        Tags updates with source="broadcast" so the client can buffer them.

        Args:
            event: Channel layer event with optional 'state', 'handler', 'payload'
        """
        if not self.view_instance:
            return
        view = self.view_instance
        _shared_render.arrived(event)

        from .push import push_tenant_matches

        if not push_tenant_matches(view, event):
            # Stamped for another tenant: not this view's push, whichever
            # group carried it here.
            logger.debug(
                "[djust] server_push on %s dropped — stamped for another tenant",
                view.__class__.__name__,
            )
            return

        try:
            # Skip our OWN self-broadcast (#1677): when a handler on THIS
            # session pushed to its own view, the originating session already
            # got the state via its direct event response. Re-rendering for the
            # redundant self-broadcast bumps the VDOM version, which under rapid
            # event bursts arrives non-sequentially at the client and triggers a
            # full-HTML recovery storm + intermittent reconnect. Other sessions
            # (sender_channel != ours) and external pushes (sender_channel is
            # None — Celery, cross-view, etc.) are unaffected.
            sender_channel = event.get("sender_channel")
            if sender_channel and sender_channel == self._origin_token():
                logger.debug(
                    "[djust] server_push on %s skipped — own self-broadcast (#1677)",
                    self.view_instance.__class__.__name__,
                )
                return

            # Yield to user events (#560) without losing the push (#3001):
            # while a user event is being processed, or while earlier pushes
            # are still queued (order), queue this one.
            if self._processing_user_event or getattr(self, "_deferred_pushes", None):
                logger.debug(
                    "[djust] server_push on %s deferred — session busy",
                    self.view_instance.__class__.__name__,
                )
                self._defer_server_push(event, owner=view)
                return

            # Acquire render lock with timeout to serialize with tick/event
            # renders. Use same 0.1s timeout as tick loop.
            try:
                await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
            except asyncio.TimeoutError:
                logger.debug(
                    "[djust] server_push on %s deferred — render lock held",
                    self.view_instance.__class__.__name__,
                )
                self._defer_server_push(event, owner=view)
                return

        except Exception as e:
            self._log_view_hook_failure(view, e, "Error in server_push: %s", e, traceback=True)
            return

        await self._run_server_push_turn(view, event)

    @_binds_tenant_of(lambda self, view, *events: view)
    @_consumer_turn("push", "server_push", releases_lock=True)
    async def _run_server_push_turn(self, view: Any, *events: Dict[str, Any]) -> None:
        """Apply pushes to the view, render once and send. Caller holds the lock.

        One ``push``/``server_push`` turn (ADR-044): the turn-middleware chain
        runs first; a refused turn applies nothing (the lock is still released).

        Always releases ``_render_lock``. The direct path passes one push;
        the deferred-push drain (#3001) passes every push queued while the
        session was busy, so a backlog costs one render, not one per push.
        Each push's hook runs in arrival order with the same guards; a hook
        that raises is logged and skipped. The turn renders unless every
        applied hook asked to skip (``_skip_render``), and sends nothing if
        every hook raised. ``view`` is the owner the pushes were addressed to,
        captured before the lock wait; if another view replaced it meanwhile,
        nothing is applied.
        """
        _shared_render.expect(view, events)
        try:
            await self._run_server_push_turn_body(view, events)
        finally:
            _shared_render.settle(view)

    async def _run_server_push_turn_body(
        self, view: Any, events: Tuple[Dict[str, Any], ...]
    ) -> None:
        """:meth:`_run_server_push_turn`, once what its render must show is noted."""
        from .worker_pool import offload_enabled

        if offload_enabled():
            from .auth.core import has_async_check_permissions

            # An ``async def`` hook must run on the loop, so a turn with one
            # keeps the stock path, which awaits it there; so does a root
            # whose ``check_permissions`` is ``async def`` (its fresh
            # authorization is awaited on the loop, before the hooks).
            if (
                view is not None
                and not has_async_check_permissions(view)
                and not any(_has_async_push_hook(view, event) for event in events)
            ):
                await self._run_server_push_turn_offloaded(view, events)
                return
        try:
            dispatch_work = False
            try:
                if offload_enabled():
                    # This path's hooks hop to the worker one by one.
                    # ``dispatch`` skipped Channels' per-message DB-connection
                    # check for this push (#3074), so run it here, once,
                    # before any hook touches the DB -- inside the ``try`` so
                    # the render lock is released whatever it raises.
                    from channels.db import aclose_old_connections

                    await aclose_old_connections()
                if view is None:
                    return
                if self.view_instance is not view:
                    return
                # One fresh authority for the whole push turn (ADR-038 E3-3).
                if not await self._authorize_explicit_consumer_turn(view):
                    return
                render = False
                for event in events:
                    # Every hook awaits: re-check the view before each push,
                    # whether or not the previous hook raised.
                    if self.view_instance is not view:
                        return
                    try:
                        await self._apply_server_push(view, event)
                    except Exception as e:  # noqa: BLE001
                        self._log_view_hook_failure(
                            view, e, "Error in server_push: %s", e, traceback=True
                        )
                        continue
                    # The hook succeeded: start_async work it queued runs once
                    # the lock is released (#2955). A raising hook queues nothing.
                    dispatch_work = True
                    # Views can set _skip_render = True in a handler to
                    # suppress the re-render cycle (e.g. sender ignoring its own
                    # broadcast). _resolve_skip_render owns the decision (#2834):
                    # _force_full_html (#1981, set_changed_keys()) wins — the
                    # explicitly requested forced render must not be silently
                    # dropped (#1646 class), and the skip flag is consumed here
                    # either way, per push.
                    if not _resolve_skip_render(view):
                        render = True
                if self.view_instance is not view or not dispatch_work:
                    return
                # A hook that changed ``push_scope`` moves the session's
                # scoped-push groups now, under the render lock (#3004).
                from .push import sync_push_scope_groups

                await sync_push_scope_groups(self, view)
                if self.view_instance is not view:
                    return
                if not render:
                    # No frame of its own (#3034): a push has no ``ref`` to
                    # acknowledge, and a bare noop let the client end an
                    # in-flight user event's loading state early. Queued side
                    # effects still go out, and the hooks' session writes are
                    # stored (#4168).
                    await self._store_no_frame_session_writes(view, "push")
                    await self._flush_all_pending("push")
                    return

                # Sync state and re-render
                # TODO: add patch compression (PATCH_COUNT_THRESHOLD) matching dispatch_event
                rendered = await self._render_background(view)
                if rendered is None:
                    return
                html, patches = rendered.html, rendered.patches

                if patches is not None:
                    if isinstance(patches, str):
                        patches = fast_json_loads(patches)
                    # Store rendered HTML for on-demand recovery, mirroring
                    # dispatch_event. Without this, request_html after a failed
                    # broadcast-triggered patch finds _recovery_html=None and
                    # forces a page reload. See #1202.
                    # Consumer-owned wire version + recovery arm in one step
                    # (#1788, #1817): _recovery_version == this frame's version.
                    wire_version = self._next_version_armed(html)
                    await self._send_update(
                        patches=patches,
                        version=wire_version,
                        broadcast=True,
                        source="broadcast",
                        **rendered.send_fields,
                    )
                else:
                    await self._send_update(
                        html=rendered.content,
                        version=self._next_version_armed(html),
                        broadcast=True,
                        source="broadcast",
                        **rendered.send_fields,
                    )
            finally:
                self._end_explicit_turn(view)
                self._render_lock.release()
                if dispatch_work and self.view_instance is view:
                    await self._dispatch_async_work(event_name=None)

        except Exception as e:
            self._log_view_hook_failure(view, e, "Error in server_push: %s", e, traceback=True)

    async def _run_server_push_turn_offloaded(
        self, view: Any, events: Tuple[Dict[str, Any], ...]
    ) -> None:
        """One worker hop for a whole server-push turn (#3074, worker pool on).

        :meth:`_run_server_push_turn` with the per-frame work moved off the
        asyncio event loop onto the session's pool thread: Django's stale
        DB-connection check, every push's state and hook, the skip decision,
        the state sync, the render and diff all run in ONE ``sync_to_async``
        hop, where the stock path makes one hop per hook, one for the render
        and one (in ``dispatch``) for the connection check. On the loop, the
        Rust patch JSON is spliced into the frame as is, instead of being
        parsed and re-serialised, whenever the frame carries nothing else.

        Same contract as the stock turn: the caller holds ``_render_lock``,
        which this releases; the wire version is allocated on the loop after
        the hop and before the send, under the lock, so frames stay in
        order; a raising hook is logged and skipped; nothing renders unless
        some hook asked for it.

        The root (#4152, ADR-038) is authorized against a fresh session INSIDE
        the hop, after the connection check and before any hook; a refusal
        runs no hook and gets the stock turn's denial. Its declared state is
        then committed on the loop, after the hop and before the frame: the
        render already ran in the hop, so a commit that fails or is deferred
        withholds the frame and discards the unseen diff baseline (the next
        update is full HTML), as a withheld stock frame does. A root whose
        ``check_permissions`` is ``async def`` keeps the stock path.
        """
        from ._view_hooks import _hook_step
        from .sync_turn import run_sync_step

        try:
            dispatch_work = False
            try:
                if self.view_instance is not view:
                    return

                def push_turn() -> Tuple[List[BaseException], bool, bool]:
                    failures: List[BaseException] = []
                    applied = render = False
                    for event in events:
                        if self.view_instance is not view:
                            break
                        try:
                            hook = self._prepare_server_push(view, event)
                            if hook is not None:
                                handler_fn, payload = hook
                                # The stock turn reaches the handler through ``call_hook``
                                # (a ``hook`` step); this one-hop turn must enter the same
                                # step, or the handler runs without the wrapper (#3646).
                                run_sync_step(view, _hook_step(handler_fn), handler_fn, **payload)
                        except Exception as exc:  # noqa: BLE001 - logged on the loop
                            failures.append(exc)
                            continue
                        applied = True
                        if not _resolve_skip_render(view):
                            render = True
                    return failures, applied, render

                result = await self._run_offloaded_turn(view, push_turn)
                if result is None:
                    return
                for exc in result.failures:
                    self._log_view_hook_failure(
                        view, exc, "Error in server_push: %s", exc, traceback=True
                    )
                # Set before a render error surfaces, as the stock turn does:
                # start_async work the hooks queued still runs (finally below).
                dispatch_work = result.applied
                if self.view_instance is not view or not result.applied:
                    return
                # A hook that changed ``push_scope`` moves the session's
                # scoped-push groups now, under the render lock (#3004) --
                # before a render error surfaces, as in the stock turn.
                from .push import sync_push_scope_groups

                await sync_push_scope_groups(self, view)
                if self.view_instance is not view:
                    return
                if not result.render:
                    # No frame of its own (#3034): a push has no ``ref`` to
                    # acknowledge, and a bare noop let the client end an
                    # in-flight user event's loading state early. Queued side
                    # effects still go out, and the hooks' session writes are
                    # stored (#4168).
                    await self._store_no_frame_session_writes(view, "push")
                    await self._flush_all_pending("push")
                    return
                rendered = await self._finish_offloaded_render(view, result)
                if rendered is not None:
                    await self._send_broadcast_render(rendered)
            finally:
                self._end_explicit_turn(view)
                self._render_lock.release()
                if dispatch_work and self.view_instance is view:
                    await self._dispatch_async_work(event_name=None)
        except Exception as e:
            self._log_view_hook_failure(view, e, "Error in server_push: %s", e, traceback=True)

    async def _run_offloaded_turn(
        self, view: Any, body: Callable[[], Tuple[List[BaseException], bool, bool]]
    ) -> Optional["_OffloadedTurn"]:
        """Run one server-originated turn in ONE worker hop (#3074, #4152, #4166).

        The shared core of the worker pool's push, tick and ``db_notify``
        turns. On the session's thread, in a single ``sync_to_async`` hop:
        Django's stale DB-connection check; a fresh authorization of the root
        (ADR-038; a refusal runs nothing else); ``body()``, the
        turn's own hooks, which returns ``(failures, applied, render)``; then,
        when something applied and asked for a render, the render and diff.

        Returns None when the root was refused (the stock denial has
        been sent), else an :class:`_OffloadedTurn`. A cancelled hop drops the
        diff baseline, since its render may have run. The caller holds the
        render lock and finishes with :meth:`_finish_offloaded_render`.
        """
        runtime = getattr(self, "_runtime", None)
        tenant = getattr(view, "_tenant", None)

        def turn() -> Optional[_OffloadedTurn]:
            from django.db import close_old_connections

            close_old_connections()
            # One fresh authority for the whole turn (ADR-038 E3-3),
            # before any hook, as the stock turn does.
            try:
                if runtime is None:
                    raise PermissionError("no runtime owns this view")
                runtime.authorize_explicit_turn_sync(view)
            except Exception:  # noqa: BLE001 — never stringified
                return None
            failures, applied, render = body()
            rendered: Any = None
            render_error: Optional[BaseException] = None
            if applied and render and self.view_instance is view:
                try:
                    with _tenant_context(tenant):
                        rendered = render_background_sync(view, runtime) or False
                except Exception as exc:  # noqa: BLE001 - re-raised on the loop
                    render_error = exc
            return _OffloadedTurn(failures, applied, render, rendered, render_error)

        try:
            result = await settle_render_operation(sync_to_async(turn)())
        except asyncio.CancelledError:
            _discard_baseline(view)
            raise
        if result is None:
            await self._deny_explicit_consumer_turn(view)
        return result

    async def _finish_offloaded_render(
        self, view: Any, result: "_OffloadedTurn"
    ) -> Optional[BackgroundRender]:
        """The loop-side tail of an offloaded turn that asked for a render.

        The root's declared state is committed before the frame. The
        stock turn commits before it renders, so a render that raised still
        leaves the hooks' state saved: commit before that error surfaces too.
        The render already ran in the hop, so a commit that fails or is
        deferred withholds the frame and discards the unseen diff baseline
        (the next update is full HTML), as a withheld stock frame does.
        Returns the render to send, or None when there is nothing to send.
        """
        runtime = getattr(self, "_runtime", None)
        rendered: Any = result.rendered
        snapshot_fields: Dict[str, Any] = {}
        if result.render and self.view_instance is view:
            committed = await self._commit_explicit_background_turn(view)
            if committed is None:
                if rendered:
                    _discard_baseline(view)
                return None
            snapshot_fields = committed
        if result.render_error is not None:
            raise result.render_error
        if self.view_instance is not view or rendered is None:
            return None  # the view was replaced before (or after) the render
        if rendered is False:
            logger.warning("Background render parameter contracts unavailable")
            await self.send_error(
                "Render parameter contracts unavailable.",
                code="render_error",
                source="async",
                _exc_info=(None, None, None),
            )
            return None
        if rendered.send_fields and runtime is not None:
            runtime._parameter_contracts_active = True
        if snapshot_fields:
            from dataclasses import replace

            rendered = replace(
                rendered, send_fields={**rendered.send_fields, "snapshot_fields": snapshot_fields}
            )
        final: BackgroundRender = rendered
        return final

    async def _commit_explicit_background_turn(self, view: Any) -> Optional[Dict[str, Any]]:
        """Commit a server-originated turn on an explicit root, before its frame.

        Persists declared state under the turn's authorized request and, when
        it committed, refreshes the client's signed snapshot (ADR-038 E3,
        decided 2026-09-22). Returns the snapshot fields to send with the
        frame, or None when the frame must be withheld (the commit failed or
        was deferred and has told the client, or the view was replaced). Pops
        the authorized request either way. Shared by :meth:`_render_background`
        and the worker-pool push turn, whose render already ran in its hop
        (#4152).
        """
        runtime = getattr(self, "_runtime", None)
        snapshot_fields: Dict[str, Any] = {}
        try:
            committed = runtime is not None and await runtime.commit_explicit_turn(
                view, source="async"
            )
            if committed and runtime is not None:
                snapshot_fields = await runtime._explicit_event_snapshot(view)
        finally:
            self._end_explicit_turn(view)
        if not committed or self.view_instance is not view:
            return None
        return snapshot_fields

    async def _send_broadcast_render(self, rendered: BackgroundRender) -> None:
        """Send a server-push render as the stock turn does, but splice the
        Rust patch JSON into the frame when the frame carries nothing else.

        The spliced frame is the same JSON object ``_send_update`` builds
        (``type``, ``patches``, ``version``, ``broadcast``, ``source``,
        ``effects``; see :func:`broadcast_render_text`); it
        skips a ``fast_json_loads`` + ``json.dumps`` round trip of the patches
        on the event loop. Anything that adds fields (DEBUG's debug payload,
        parameter contracts, a signed snapshot) takes the
        ``_send_update`` path unchanged. One wire version per frame, allocated
        (and recovery armed) before any branch.
        """
        html, patches = rendered.html, rendered.patches
        version = self._next_version_armed(html)
        if patches is None:
            await self._send_update(
                html=rendered.content,
                version=version,
                broadcast=True,
                source="broadcast",
                **rendered.send_fields,
            )
            return
        if isinstance(patches, str) and not rendered.send_fields:
            from django.conf import settings

            if not getattr(settings, "DEBUG", False):
                # ``_send_frame`` is the socket's own chokepoint and does not
                # go through a slot's ``send_json``, so the frame of a view
                # beside the page view is addressed here (#3692); a frame
                # without it is applied to the page's container.
                from ._render_frame import raise_collected

                target = getattr(self, "target_id", None)
                errors: List[BaseException] = []
                await self._send_frame(
                    text_data=broadcast_render_text(
                        patches, version, target, await self._broadcast_effects(errors)
                    )
                )
                raise_collected(errors)
                await self._finish_turn_effects()
                return
        if isinstance(patches, str):
            patches = fast_json_loads(patches)
        await self._send_update(
            patches=patches,
            version=version,
            broadcast=True,
            source="broadcast",
            **rendered.send_fields,
        )

    async def _broadcast_effects(
        self, errors: Optional[List[BaseException]] = None
    ) -> List[Dict[str, Any]]:
        from ._render_frame import adrain_effects

        return await adrain_effects(self.view_instance, errors=errors)

    async def _apply_server_push(self, view: Any, event: Dict[str, Any]) -> None:
        """Apply one push's ``state`` and call its handler (the push's hook)."""
        hook = self._prepare_server_push(view, event)
        if hook is not None:
            handler_fn, payload = hook
            # An ``async def`` hook is awaited on the loop; a sync one runs
            # off it, as it always has.
            await call_hook(handler_fn, **payload)

    @staticmethod
    def _prepare_server_push(
        view: Any, event: Dict[str, Any]
    ) -> Optional[Tuple[Callable[..., Any], Dict[str, Any]]]:
        """Apply one push's ``state``; return its allowed handler and payload.

        Synchronous so the offloaded push turn (#3074) can run it on the
        session's worker thread; :meth:`_apply_server_push` runs it on the
        loop and calls the handler through ``call_hook`` (an ``async def``
        hook on the loop, a sync one through ``sync_to_async``).
        """
        # Apply state updates before handler call so the handler can read
        # the new values. _sync_state_to_rust runs after both to push the
        # final Python state to Rust for rendering.
        state = event.get("state")
        if state and isinstance(state, dict):
            # Apply via safe_setattr — the same guard every other
            # state-restore sink uses (snapshot restore at ~:2311,
            # mixins/request.py). A channel-layer
            # attacker (the framework's own stated threat model, see the
            # restricted handler path just below) must NOT be able to
            # overwrite dunders (__class__/__init__), framework internals
            # (_framework_attrs/_components/_rust_view), or private `_`
            # state via mass assignment (#F21, CWE-915/CWE-913).
            from .security import safe_setattr

            for key, value in state.items():
                safe_setattr(view, key, value, allow_private=False)

        # Call handler if specified — restricted to handle_* prefixed,
        # @event_handler-decorated or @push_handler-marked methods to prevent
        # arbitrary method calls if an attacker gains access to the channel
        # layer backend.
        handler_name = event.get("handler")
        if handler_name:
            handler_fn = getattr(view, handler_name, None)
            if handler_fn and callable(handler_fn):
                from .decorators import is_event_handler, is_push_only

                if not (
                    handler_name.startswith("handle_")
                    or is_event_handler(handler_fn)
                    or is_push_only(view, handler_name, handler_fn)
                ):
                    logger.warning(
                        "server_push: blocked handler %r — must be handle_*, "
                        "@event_handler or @push_handler",
                        handler_name,
                    )
                else:
                    return handler_fn, event.get("payload") or {}
        return None

    def _defer_server_push(self, event: Dict[str, Any], owner: Any = _ACTIVE_VIEW) -> None:
        """Queue a push that found the session busy, and make sure a drain runs.

        An identical push already waiting is superseded, not repeated: the
        queue keeps one entry per distinct push, at the position of its
        latest arrival. Without this a push stream faster than the render
        (a 100 ms room clock) would keep the queue full and the viewer
        seconds behind for good; repeated identical pushes coalesce the way
        ticks do. The queue is also bounded; past the bound the OLDEST push
        is dropped, so the most recent state still arrives (#3001). Each
        entry remembers the view it was addressed to: a push queued before a
        live_redirect or disconnect is dropped rather than applied to a
        different view.
        """
        queue = getattr(self, "_deferred_pushes", None)
        if queue is None:
            queue = self._deferred_pushes = collections.deque(maxlen=_MAX_DEFERRED_PUSHES)
        # ``owner`` is the view the push was addressed to, captured before any
        # lock wait: a view swapped in meanwhile must not receive it.
        view = self.view_instance if owner is _ACTIVE_VIEW else owner
        for queued in list(queue):
            if queued[0] is view and queued[1] == event:
                queue.remove(queued)
                _shared_render.superseded(event)
        if len(queue) == queue.maxlen:
            logger.debug("[djust] deferred server_push queue full — dropping the oldest")
        queue.append((view, event))
        task = getattr(self, "_push_drain_task", None)
        if task is None or task.done():
            self._push_drain_task = asyncio.ensure_future(self._drain_deferred_pushes())

    async def _drain_deferred_pushes(self) -> None:
        """Replay this view's deferred pushes in order, each as soon as its lock frees.

        Each view has its own queue and drain (#3252): a push waits only for the
        view it is addressed to.
        """
        from .push import push_tenant_matches

        queue = self._deferred_pushes
        while queue:
            # Unbounded wait is right here: this runs in its own task, not in
            # the dispatch loop, so it blocks nothing; whoever holds the lock
            # (a user event, a background result, a tick) releases it.
            await self._render_lock.acquire()
            # Take what is queued for the view mounted now: one turn, one
            # render (#3001). Entries for a view that has since been replaced
            # are dropped.
            view = self.view_instance
            events: List[Dict[str, Any]] = []
            for queued_view, event in list(queue):
                queue.remove((queued_view, event))
                if view is None or queued_view is not view:
                    continue
                # Check the tenant again, as on arrival: the turn that held
                # the lock may have moved the view to another tenant
                # (set_tenant()) after the push was queued.
                if not push_tenant_matches(view, event):
                    logger.debug(
                        "[djust] server_push on %s dropped — stamped for another tenant",
                        view.__class__.__name__,
                    )
                    continue
                events.append(event)
            if not events:
                self._render_lock.release()
                continue
            # A view beside the page view runs on a stand-in: the turn is the
            # consumer's code, with the stand-in as ``self``.
            owner_class: Any = type(getattr(self, "_slot_consumer", self))
            await owner_class._run_server_push_turn(self, view, *events)

    def _cancel_deferred_pushes(self, view: Any = None) -> None:
        """Drop queued pushes and stop the drains (disconnect / view teardown).

        With ``view``, only the pushes queued for that view go; the drains keep
        running. Covers the page view and every view beside it.
        """
        owners: List[Any] = [self, *(slot.facade for slot in list(self._slot_map().values()))]
        for owner in owners:
            owner._cancel_own_deferred_pushes(view)

    def _cancel_own_deferred_pushes(self, view: Any = None) -> None:
        """:meth:`_cancel_deferred_pushes` for the one view ``self`` runs."""
        # getattr: test doubles and subclasses may skip __init__.
        queue = getattr(self, "_deferred_pushes", None)
        if view is not None:
            if queue:
                for queued in [q for q in queue if q[0] is view]:
                    queue.remove(queued)
            return
        if queue is not None:
            queue.clear()
        task = getattr(self, "_push_drain_task", None)
        self._push_drain_task = None
        if task is not None and not task.done():
            task.cancel()

    async def client_push_event(self, event: Dict[str, Any]) -> None:
        """
        Handle a direct push_event from the channel layer (via push_event_to_view).

        Sends the event directly to the client without re-rendering. Dropped
        when this connection has no mounted view, like ``server_push``.
        """
        for consumer in self._channel_targets(event):
            await consumer._deliver_client_push_event(consumer.view_instance, event)

    @_consumer_turn("push", "client_push", locked=False)
    async def _deliver_client_push_event(self, view: Any, event: Dict[str, Any]) -> None:
        """Send one ``push_event`` effect to this view's client (a ``push`` turn, ADR-044).

        The payload is data the viewer may no longer be entitled to, so the
        turn is authorized against the stored session first, every time.
        """
        if self.view_instance is not view:
            return
        async with self._render_lock:
            if self.view_instance is not view:
                return
            try:
                if not await self._authorize_explicit_consumer_turn(view):
                    return
            finally:
                self._end_explicit_turn(view)
        from ._render_frame import render_frame

        await self.send_json(
            render_frame(
                source="push",
                effects=[
                    {
                        "kind": "push_event",
                        "event": event.get("event", ""),
                        "payload": event.get("payload", {}),
                    }
                ],
            )
        )

    async def db_notify(self, event: Dict[str, Any]) -> None:
        """Handle a PostgreSQL NOTIFY forwarded by ``PostgresNotifyListener``.

        Each mounted view that subscribed to the channel handles it in its own
        turn (#3252); see :meth:`_db_notify_to_view`.
        """
        channel = event.get("channel", "")
        routed = {**event, "group": f"djust_db_notify_{channel}"}
        for consumer in self._channel_targets(routed):
            await type(self)._db_notify_to_view(consumer, event)

    @_binds_tenant_of(lambda self, event: self.view_instance)
    async def _db_notify_to_view(self, event: Dict[str, Any]) -> None:
        """Handle a PostgreSQL NOTIFY for the view ``self`` runs.

        The listener calls ``group_send("djust_db_notify_<channel>", ...)``
        when a NOTIFY arrives on the wire. Every consumer whose view
        subscribed via ``self.listen(<channel>)`` receives this event.

        Flow:
          1. Dispatch a ``handle_info({"type": "db_notify", ...})`` call on
             the view (runs under the render lock to serialize with
             ticks and user events).
          2. Re-sync state to Rust and emit VDOM patches via the same
             ``source="broadcast"`` path as ``server_push``.

        **Best-effort under contention (#813).** The render lock is acquired
        with a 100ms timeout; if a user event or earlier notification is
        still holding the lock, this db_notify is **silently dropped**
        (debug-logged). The dropped notification does NOT queue — under
        bursty notification streams, some re-renders will be skipped. If
        strict "every notify causes a render" semantics are required,
        de-dupe by primary key in your ``handle_info`` and use
        ``self.server_push`` / ``self.live_patch`` from a handler that
        owns the lock. The tradeoff here is deliberate: NOTIFY messages
        carry no delivery guarantee anyway (Postgres drops them on
        connection failure), and silently dropping contended renders is
        preferable to deadlock or unbounded queue growth.
        """
        if not self.view_instance:
            return
        view = self.view_instance

        _shared_render.arrived(event)
        channel = event.get("channel", "")
        payload = event.get("payload", {})
        message = {"type": "db_notify", "channel": channel, "payload": payload}

        try:
            # Yield to user events: version interleaving is the same risk
            # as server_push (#560).
            if self._processing_user_event:
                logger.debug(
                    "[djust] db_notify on %s skipped — user event in progress",
                    self.view_instance.__class__.__name__,
                )
                return

            try:
                await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
            except asyncio.TimeoutError:
                logger.debug(
                    "[djust] db_notify on %s skipped — render lock held",
                    self.view_instance.__class__.__name__,
                )
                return

            # ``view`` is the owner captured before the lock wait: a view
            # swapped in while waiting must not receive this notification.
            # The rest is one ``push`` turn (ADR-044) and releases the lock.
            _shared_render.expect(view, [event])
            try:
                await self._db_notify_locked(view, message)
            finally:
                _shared_render.settle(view)
        except Exception as e:  # noqa: BLE001
            self._log_view_hook_failure(view, e, "Error in db_notify: %s", e, traceback=True)

    @_consumer_turn("push", "db_notify", releases_lock=True)
    async def _db_notify_locked(self, view: Any, message: Dict[str, Any]) -> None:
        """The locked part of :meth:`_db_notify_to_view` (a ``push``/``db_notify`` turn).

        Caller holds ``_render_lock``; this always releases it. With the
        worker pool on, a sync ``handle_info`` on a view whose
        ``check_permissions`` is sync takes the one-hop turn
        (:meth:`_run_db_notify_turn_offloaded`, #4166).
        """
        from .worker_pool import offload_enabled

        pooled = offload_enabled()
        if pooled and self._offloads_server_turn(view, "info"):
            await self._run_db_notify_turn_offloaded(view, message)
            return
        dispatch_work = False
        try:
            if pooled:
                # ``dispatch`` skipped Channels' per-message DB-connection
                # check for this message (#4166): run it once, before any
                # hook touches the DB, inside the ``try`` so the render lock
                # is released whatever it raises.
                from channels.db import aclose_old_connections

                await aclose_old_connections()
            if self.view_instance is not view:
                return
            if not await self._authorize_explicit_consumer_turn(view):
                return
            handler = getattr(self.view_instance, "handle_info", None)
            if handler and callable(handler):
                try:
                    await call_hook(handler, message)
                    # start_async work handle_info queued runs once the
                    # lock is released (#2955).
                    dispatch_work = True
                except Exception as exc:  # noqa: BLE001
                    self._log_handle_info_failure(view, exc)
                    return

            if self.view_instance is not view:
                return
            # handle_info may have moved the session (#3004).
            from .push import sync_push_scope_groups

            await sync_push_scope_groups(self, view)
            if self.view_instance is not view:
                return
            # _resolve_skip_render owns the decision (#2834):
            # _force_full_html (#1981, set_changed_keys()) wins over
            # _skip_render — the explicitly requested forced render must
            # not be silently dropped (#1646 class), and the skip flag
            # is consumed here either way.
            if _resolve_skip_render(self.view_instance):
                # No noop frame for a notification (#3034), as for
                # server_push; queued side effects still go out, and the
                # hook's session writes are stored (#4168).
                await self._store_no_frame_session_writes(view, "db_notify")
                await self._flush_all_pending("notify")
                return

            rendered = await self._render_background(view)
            if rendered is None:
                return
            html, patches = rendered.html, rendered.patches

            if patches is not None:
                if isinstance(patches, str):
                    patches = fast_json_loads(patches)
                # Render-send: arm recovery so _recovery_version tracks this
                # db_notify broadcast's version (#1817), mirroring server_push.
                # ``html`` is the pre-strip render from render_with_diff() above.
                await self._send_update(
                    patches=patches,
                    version=self._next_version_armed(html),
                    broadcast=True,
                    source="broadcast",
                    **rendered.send_fields,
                )
            else:
                await self._send_update(
                    html=rendered.content,
                    version=self._next_version_armed(html),
                    broadcast=True,
                    source="broadcast",
                    **rendered.send_fields,
                )
            await self._flush_notify_activity(view)
        finally:
            self._end_explicit_turn(view)
            self._render_lock.release()
            if dispatch_work and self.view_instance is view:
                await self._dispatch_async_work(event_name=None)

    @staticmethod
    async def _store_no_frame_session_writes(view: Any, source: str) -> None:
        """A server-originated turn that renders nothing has no commit: store
        what its hooks wrote to ``request.session`` anyway, for both exposure
        policies (#4168). Free when nothing was written."""
        from .runtime import store_turn_session_writes

        await store_turn_session_writes(view, source)

    def _log_handle_info_failure(self, view: Any, exc: BaseException) -> None:
        self._log_view_hook_failure(
            view,
            exc,
            "db_notify: handle_info raised on %s: %s",
            view.__class__.__name__,
            exc,
            traceback=True,
        )

    async def _flush_notify_activity(self, view: Any) -> None:
        """After a ``db_notify`` frame: drain the deferred events of an
        activity ``handle_info`` flipped to visible, in the same round-trip
        (v0.7.0). A safe no-op when no deferred events exist."""
        current = self.view_instance
        if current is not None and hasattr(current, "_flush_deferred_activity_events"):
            try:
                from .runtime import _owned_descendants

                # Owned embedded children too (#4179): snapshot first, so a
                # child a released handler disposes reaches the ownership check.
                children = _owned_descendants(current)
                await current._flush_deferred_activity_events(self)
                for child in children:
                    if getattr(child, "_deferred_activity_events", None) and hasattr(
                        child, "_flush_deferred_activity_events"
                    ):
                        await child._flush_deferred_activity_events(self)
            except Exception as exc:  # noqa: BLE001
                self._log_view_hook_failure(
                    view,
                    exc,
                    "dj_activity: deferred-event flush raised (db_notify path)",
                    traceback=True,
                )

    @staticmethod
    def _offloads_server_turn(view: Any, hook_role: str) -> bool:
        """Whether a tick or ``db_notify`` turn takes the pool's one hop (#4166).

        ``hook_role`` is ``"tick"`` or ``"info"`` (the view's ``handle_<role>``).
        Called with the pool on. An ``async def`` hook must run on the loop,
        and a root whose ``check_permissions`` is ``async def`` is
        authorized on the loop before its hook: both keep the stock path, as
        for the push turn (#4152).
        """
        from .auth.core import has_async_check_permissions

        if view is None:
            return False
        if has_async_check_permissions(view):
            return False
        hook = getattr(view, "handle_" + hook_role, None)
        return not (hook is not None and callable(hook) and is_async_hook(hook))

    async def _run_db_notify_turn_offloaded(self, view: Any, message: Dict[str, Any]) -> None:
        """One worker hop for a ``db_notify`` turn (#4166, worker pool on).

        :meth:`_db_notify_locked` through :meth:`_run_offloaded_turn`: the
        connection check, an explicit root's authorization, ``handle_info``,
        the skip decision and the render run in ONE hop; an explicit root's
        commit runs on the loop before the frame, and a failed commit
        withholds the frame and drops the diff baseline. Same contract as the
        stock turn: releases ``_render_lock``; a raising ``handle_info`` is
        logged, renders nothing and dispatches no work.
        """
        from ._view_hooks import _hook_step
        from .sync_turn import run_sync_step

        dispatch_work = False
        try:
            if self.view_instance is not view:
                return
            handler = getattr(view, "handle_info", None)
            has_handler = bool(handler and callable(handler))

            def notify_turn() -> Tuple[List[BaseException], bool, bool]:
                if handler is not None and has_handler:
                    try:
                        # The stock turn reaches it through ``call_hook``: the
                        # same ``hook`` step (#3646).
                        run_sync_step(view, _hook_step(handler), handler, message)
                    except Exception as exc:  # noqa: BLE001 - logged on the loop
                        return [exc], False, False
                return [], True, not _resolve_skip_render(view)

            result = await self._run_offloaded_turn(view, notify_turn)
            if result is None:
                return
            if result.failures:
                self._log_handle_info_failure(view, result.failures[0])
                return
            # start_async work handle_info queued runs once the lock is
            # released (#2955).
            dispatch_work = has_handler
            if self.view_instance is not view:
                return
            # handle_info may have moved the session (#3004).
            from .push import sync_push_scope_groups

            await sync_push_scope_groups(self, view)
            if self.view_instance is not view:
                return
            if not result.render:
                # No noop frame for a notification (#3034); queued side
                # effects still go out, and the hook's session writes are
                # stored (#4168).
                await self._store_no_frame_session_writes(view, "db_notify")
                await self._flush_all_pending("notify")
                return
            rendered = await self._finish_offloaded_render(view, result)
            if rendered is None:
                return
            await self._send_broadcast_render(rendered)
            await self._flush_notify_activity(view)
        finally:
            self._end_explicit_turn(view)
            self._render_lock.release()
            if dispatch_work and self.view_instance is view:
                await self._dispatch_async_work(event_name=None)

    async def _render_background(
        self, view: Any, *, skip_unchanged: bool = False
    ) -> Optional[BackgroundRender]:
        """Capture one background render under the caller's existing render lock.

        The root's turn was authorized at its start; its declared state is
        committed here, before the frame, and a failed save withholds the
        render (ADR-038 E3).

        ``skip_unchanged`` (async results, #4123): when nothing the template
        reads changed since the last render and the frame's snapshot fields
        would tell the page nothing new, nothing is rendered and the result is
        ``unchanged``: the caller sends no frame. The client's loading state
        ends with the batch's ``async_complete`` (#4309), not with this frame.
        """
        if self.view_instance is not view:
            return None
        runtime = getattr(self, "_runtime", None)
        snapshot_fields: Dict[str, Any] = {}
        serial_before = turn_serial(view) if skip_unchanged else None
        committed = await self._commit_explicit_background_turn(view)
        if committed is None:
            return None
        snapshot_fields = committed
        skip = skip_unchanged and snapshot_delivers_nothing(snapshot_fields, serial_before)
        with _tenant_context(getattr(view, "_tenant", None)):
            rendered = await render_background(view, runtime, skip_unchanged=skip)
        if self.view_instance is not view:
            return None
        if rendered is not None and rendered.unchanged:
            return rendered
        if rendered is None:
            logger.warning("Background render parameter contracts unavailable")
            await self.send_error(
                "Render parameter contracts unavailable.",
                code="render_error",
                # Error correlation reserves "async" for unsolicited errors:
                # tick/broadcast sources are only categories for render frames.
                source="async",
                _exc_info=(None, None, None),
            )
            return None
        if rendered.send_fields and runtime is not None:
            runtime._parameter_contracts_active = True
        if snapshot_fields:
            from dataclasses import replace

            rendered = replace(
                rendered, send_fields={**rendered.send_fields, "snapshot_fields": snapshot_fields}
            )
        return rendered

    async def _run_tick(self, interval_ms: int) -> None:
        """
        Periodic tick loop. Calls :meth:`_tick_once` every ``interval_ms``
        milliseconds until the view goes away or the task is cancelled.

        The loop is deliberately this thin: everything that decides whether a
        tick renders and sends lives in :meth:`_tick_once`, which a test can
        drive directly instead of waiting on a real timer. The end-to-end test
        that waited for a real 50ms tick to fire was flaky under CPU load — the
        first render can exceed the sampling window, so a pass/fail gate on it
        is a wall-clock race (#2124, the class canonized by #1795 / #1830).
        """
        interval_s = interval_ms / 1000.0
        # The view this loop ticks for. The runtime starts the task inside its
        # mount, after assigning the view to itself but before the consumer
        # reads it back (#2945).
        runtime = getattr(self, "_runtime", None)
        own_view = getattr(runtime, "view_instance", None)
        if own_view is None:
            own_view = self.view_instance
        try:
            while True:
                await asyncio.sleep(interval_s)
                # The socket is gone: stop, whatever view_instance says. A
                # consumer whose disconnect() never ran would otherwise tick
                # (and heartbeat presence) forever (#3000).
                if getattr(self, "_ws_close_sent", False):
                    break
                view = self.view_instance
                if own_view is not None and view is not None and view is not own_view:
                    # Another view was mounted on this socket; it has its own
                    # tick task.
                    break
                if not view:
                    # Not read back yet: wait for the next beat while the
                    # runtime still holds our mounting view, instead of
                    # stopping for good (#2945). A refused mount, a teardown
                    # or a disconnect clears or replaces the runtime's view,
                    # so the loop still stops then.
                    if own_view is not None and getattr(runtime, "view_instance", None) is own_view:
                        continue
                    break
                try:
                    await self._tick_once()
                except Exception as e:
                    self._log_view_hook_failure(
                        view, e, "Error in tick handler: %s", e, traceback=True
                    )
        except asyncio.CancelledError:
            pass  # Normal shutdown path when tick loop is cancelled

    async def _tick_once(self) -> bool:
        """One tick iteration: run ``handle_tick``, render, send. Returns
        whether a patch or full-HTML frame was actually sent.

        Event sequencing (#560):
        - Skips render when handle_tick() doesn't change any public assigns
        - Skips render (and the second ``_snapshot_assigns`` call) when
          ``handle_tick()`` sets ``_skip_render = True``, via the shared
          ``_resolve_skip_render`` decision also used by server_push /
          db_notify / the runtime event spine (#2834, #2822) so a tick
          handler that knows it changed nothing (e.g. an early return for a
          non-host session) doesn't pay for change-detection fingerprinting
          it already knows is a no-op. ``_force_full_html`` (#1981) always
          wins over ``_skip_render`` — on every path, not just here.
        - Acquires _render_lock to serialize with event handlers
        - Yields to user events: if a user event is being processed, the
          tick is skipped instead of blocking
        - Tags tick updates with source="tick" so the client can buffer
          them during pending user event round-trips

        Every early return here is a SKIP, not a stop — the caller keeps
        ticking. The one condition that stops the loop (no view instance) is
        checked by the caller, so calling this directly with no view is a
        no-op rather than a crash.
        """
        if not self.view_instance:
            return False
        view = self.view_instance

        # User events take priority over ticks (#560). If a user event is
        # currently being processed, skip this tick entirely — the next tick
        # interval will pick up any changes. This prevents version
        # interleaving.
        if self._processing_user_event:
            logger.debug(
                "[djust] Tick on %s deferred — user event in progress",
                self.view_instance.__class__.__name__,
            )
            return False

        # Acquire render lock to serialize with event handlers. Use a short
        # timeout so ticks don't block indefinitely if an event handler is
        # slow.
        try:
            await _acquire_render_lock(self._render_lock, _SERVER_TURN_LOCK_WAIT_S)
        except asyncio.TimeoutError:
            logger.debug(
                "[djust] Tick on %s skipped — render lock held",
                self.view_instance.__class__.__name__,
            )
            return False

        # ``view`` is the owner captured before the lock wait: a view swapped
        # in while waiting must not be ticked by this task. The rest of the
        # tick is one ``push`` turn (ADR-044) and releases the lock.
        return bool(await self._tick_locked(view))

    @_consumer_turn("push", "tick", releases_lock=True)
    async def _tick_locked(self, view: Any) -> bool:
        """The locked part of :meth:`_tick_once` (a ``push``/``tick`` turn).

        Caller holds ``_render_lock``; this always releases it. With the
        worker pool on, a sync ``handle_tick`` on a view whose
        ``check_permissions`` is sync takes the one-hop turn
        (:meth:`_run_tick_turn_offloaded`, #4166).
        """
        from .worker_pool import offload_enabled

        if offload_enabled() and self._offloads_server_turn(view, "tick"):
            return await self._run_tick_turn_offloaded(view)
        dispatch_work = False
        try:
            if self.view_instance is not view:
                return False
            if not await self._authorize_explicit_consumer_turn(view):
                return False
            # Snapshot state before tick to detect changes
            pre_assigns = _snapshot_assigns(self.view_instance)

            await call_tick(self.view_instance)
            # start_async work handle_tick queued runs once the lock is
            # released (#2955).
            dispatch_work = True

            if self.view_instance is not view:
                return False
            # handle_tick may have moved the session (#3004).
            from .push import sync_push_scope_groups

            await sync_push_scope_groups(self, view)
            if self.view_instance is not view:
                return False
            # Views can set _skip_render = True inside handle_tick to
            # suppress the re-render cycle entirely (e.g. an early return
            # for a non-host session), which also skips the second
            # _snapshot_assigns() call below — the expensive half of the
            # tick's change-detection cost (#2822). _resolve_skip_render
            # owns the decision (#2834): it consumes the flag so a stale
            # True never leaks into the next tick, and _force_full_html
            # (#1981) wins over _skip_render — a handler that explicitly
            # asked for a forced full-HTML render must not be silently
            # dropped by a concurrently-set _skip_render.
            if _resolve_skip_render(self.view_instance):
                logger.debug(
                    "[djust] Tick on %s skipped render via _skip_render",
                    self.view_instance.__class__.__name__,
                )
                await self._store_no_frame_session_writes(view, "tick")  # #4168
                await self._flush_all_pending("tick")
                return False

            # Skip render if tick handler didn't change any state.
            # Honor _force_full_html (set by set_changed_keys(), #1981)
            # like the event paths do (runtime.py) — an
            # in-place mutation inside handle_tick is invisible to the
            # snapshot, so without this guard the hatch would be
            # silently dropped on the tick path (#1646 parallel-path).
            force_full_html = getattr(self.view_instance, "_force_full_html", False)
            post_assigns = _snapshot_assigns(self.view_instance)
            if (
                pre_assigns == post_assigns
                and not force_full_html
                and not rows_written(self.view_instance)
            ):
                logger.debug(
                    "[djust] Tick on %s produced no state changes, skipping render",
                    self.view_instance.__class__.__name__,
                )
                await self._store_no_frame_session_writes(view, "tick")  # #4168
                await self._flush_all_pending("tick")
                return False

            rendered = await self._render_background(view)
            if rendered is None:
                return False
            await self._send_tick_render(rendered)
            return True
        finally:
            self._end_explicit_turn(view)
            self._render_lock.release()
            if dispatch_work and self.view_instance is view:
                await self._dispatch_async_work(event_name=None)

    async def _run_tick_turn_offloaded(self, view: Any) -> bool:
        """One worker hop for a tick turn (#4166, worker pool on).

        :meth:`_tick_locked` through :meth:`_run_offloaded_turn`: an explicit
        root's authorization, the change-detection snapshots around
        ``handle_tick``, the skip decision and the render run in ONE hop (the
        render lock is held across it, so nothing else changes the view
        between the snapshots and the call); an explicit root's commit runs on
        the loop before the frame, and a failed commit withholds the frame and
        drops the diff baseline. Same contract as the stock tick: releases
        ``_render_lock``; ``handle_tick`` raising propagates and dispatches no
        work; a failure after it ran dispatches its work, then propagates.
        """
        from .sync_turn import run_sync_step

        dispatch_work = False
        try:
            if self.view_instance is not view:
                return False
            decision = {"skip": False}

            def tick_turn() -> Tuple[List[BaseException], bool, bool]:
                before = _snapshot_assigns(view)
                run_sync_step(view, "tick", view.handle_tick)
                # handle_tick ran: a later failure is reported after the
                # caller marks its queued work for dispatch, as in the stock
                # path.
                try:
                    if _resolve_skip_render(view):
                        decision["skip"] = True
                        return [], True, False
                    if getattr(view, "_force_full_html", False):
                        return [], True, True
                    unchanged = before == _snapshot_assigns(view) and not rows_written(view)
                    return [], True, not unchanged
                except Exception as exc:  # noqa: BLE001 - re-raised on the loop
                    return [exc], True, False

            result = await self._run_offloaded_turn(view, tick_turn)
            if result is None:
                return False
            # start_async work handle_tick queued runs once the lock is
            # released (#2955).
            dispatch_work = True
            if result.failures:
                raise result.failures[0]
            if self.view_instance is not view:
                return False
            # handle_tick may have moved the session (#3004).
            from .push import sync_push_scope_groups

            await sync_push_scope_groups(self, view)
            if self.view_instance is not view:
                return False
            if not result.render:
                logger.debug(
                    "[djust] Tick on %s %s",
                    view.__class__.__name__,
                    "skipped render via _skip_render"
                    if decision["skip"]
                    else "produced no state changes, skipping render",
                )
                await self._store_no_frame_session_writes(view, "tick")  # #4168
                await self._flush_all_pending("tick")
                return False
            rendered = await self._finish_offloaded_render(view, result)
            if rendered is None:
                return False
            await self._send_tick_render(rendered)
            return True
        finally:
            self._end_explicit_turn(view)
            self._render_lock.release()
            if dispatch_work and self.view_instance is view:
                await self._dispatch_async_work(event_name=None)

    async def _send_tick_render(self, rendered: BackgroundRender) -> None:
        """Send a tick's render, tagged ``source="tick"`` (#560)."""
        html, patches = rendered.html, rendered.patches
        if patches is not None:
            if isinstance(patches, str):
                patches = fast_json_loads(patches)
            # Render-send: arm recovery so _recovery_version tracks this
            # tick's version (#1817). ``html`` is the pre-strip render from
            # render_with_diff().
            await self._send_update(
                patches=patches,
                version=self._next_version_armed(html),
                event_name="tick",
                source="tick",
                **rendered.send_fields,
            )
            return
        await self._send_update(
            html=rendered.content,
            version=self._next_version_armed(html),
            event_name="tick",
            source="tick",
            **rendered.send_fields,
        )

    @classmethod
    async def broadcast_reload(cls, file_path: str) -> None:
        """
        Broadcast a reload message to all connected clients.

        This is called by the hot reload file watcher when files change.

        Args:
            file_path: Path of the file that changed
        """
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer:
            await channel_layer.group_send(
                "djust_hotreload",
                {
                    "type": "hotreload",
                    "file": file_path,
                },
            )


class LiveViewRouter:
    """
    Router for LiveView WebSocket connections.

    Maps URL patterns to LiveView classes.
    """

    _routes: Dict[str, type] = {}

    @classmethod
    def register(cls, path: str, view_class: type) -> None:
        """Register a LiveView route"""
        cls._routes[path] = view_class

    @classmethod
    def get_view(cls, path: str) -> Optional[type]:
        """Get the view class for a path"""
        return cls._routes.get(path)
