"""
WebSocket consumer for LiveView real-time updates
"""

import asyncio
import collections  # noqa: F401
import contextlib  # noqa: F401
import functools
import inspect  # noqa: F401
import json
import logging
import msgpack  # noqa: F401
import time
import uuid  # noqa: F401
import weakref  # noqa: F401
import zlib  # noqa: F401
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Awaitable,  # noqa: F401
    Callable,
    ContextManager,
    Deque,  # noqa: F401
    Dict,
    Hashable,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)
from asgiref.sync import sync_to_async  # noqa: F401
from channels.generic.websocket import AsyncWebsocketConsumer  # noqa: F401

from djust._internal.transport.view_hooks import call_async_result  # noqa: F401
from djust._internal.render import shared_render as _shared_render  # noqa: F401
from djust._internal.state.held_rows import recorded_child_render
from djust._internal.render.background_render import (  # noqa: F401
    BackgroundRender,
    _discard_baseline,
    render_background,
    render_background_sync,
    snapshot_delivers_nothing,
)
from djust._internal.state.automatic_state import turn_serial  # noqa: F401
from djust._internal.transport.protocol import (  # noqa: F401
    MOUNT_VERBS,
    PROTOCOL_CLOSE_CODE,
    PROTOCOL_FIELD,
    PROTOCOL_VERSION,
    frame_protocol_ok,
    legacy_ws_cooldown,
    reload_frame,
)
from djust._internal.render.render_operation import settle_render_operation  # noqa: F401
from djust._internal.render.child_rendering import reconcile_child_render
from djust._internal.state import per_turn as _per_turn
from djust.change_detection import (
    CONTAINER_TYPES,
    AssignsSnapshot,
    changed_keys_after,
    deep_fingerprint,
    fingerprints_by_content,
    native_digest,
    object_leaf,
    warn_fingerprint_truncated,
)
from djust.serialization import DjangoJSONEncoder, fast_json_loads  # noqa: F401
from djust._internal.exposure.diagnostics import owned_diagnostic_scope  # noqa: F401
from djust.security import handle_exception, sanitize_for_log  # noqa: F401
from djust.config import config as djust_config  # noqa: F401
from djust.rate_limit import ConnectionRateLimiter, ip_tracker  # noqa: F401
from djust.websocket_utils import (
    _check_event_security,  # noqa: F401 - re-exported for tests
    _ensure_handler_rate_limit,  # noqa: F401 - re-exported for tests
    _post_only_rules_deny,  # noqa: F401
    _safe_error,  # noqa: F401
)
from djust.signals import full_html_update, liveview_server_error
from djust._internal.transport.view_lanes import ViewLane  # noqa: F401
from djust._internal.transport.view_slots import ViewSlot, valid_target_id  # noqa: F401
from djust._internal.transport.outbound_buffer import (  # noqa: F401
    OutboundBuffer,
    outbound_buffer_limit,
)
from djust._internal.transport.turn_ports import ConsumerTurnPort  # noqa: F401
from djust.turns import Turn, run_turn

if TYPE_CHECKING:
    pass

logger = logging.getLogger("djust.websocket")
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
        from djust.tenants.middleware import tenant_context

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
        from djust.tenants.middleware import set_current_tenant

        set_current_tenant(tenant)
    except Exception:  # noqa: BLE001 — tenants is optional; never break the live path
        pass


__all__ = [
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
    from djust.security.origin import missing_origin_allowed, origin_rejection, scope_origin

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
from djust.security.mount import validate_mount_url as _validate_mount_url  # noqa: E402, F401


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
    from djust.change_detection import CHANGE_DETECTION_IGNORED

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
    from djust._internal.state.component_subscriptions import ComponentDeclaration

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
            # A date, Decimal or UUID by value, any other object by identity:
            # reassignment is detected, in-place mutation is not (same as
            # Phoenix LiveView). Not ``id()``: a handler that assigns twice can
            # put its second object at the first one's address.
            snapshot[k] = object_leaf(v)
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
    """The render one worker-pool hop of a server-originated turn made (#4166)."""

    #: None (none ran), False (parameter contracts unavailable) or a
    #: :class:`BackgroundRender`.
    rendered: Any
    render_error: Optional[BaseException]


def _resolve_skip_render(view_instance: Any) -> bool:
    """Resolve the per-turn skip-render decision — the single owner of the
    ``_skip_render`` vs ``_force_full_html`` precedence (#2834).

    Every render turn (the runtime's event spine and its replay of a released
    activity event, server_push, db_notify and the tick) ends in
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
    from djust._internal.exposure.core import ExposureError

    try:
        from djust.sync_turn import run_sync_step

        context = run_sync_step(child_view, "render", child_view.get_context_data)
        if "view" in context:
            raise ExposureError("Explicit child context contains a reserved name")
        from django.template import engines
        from djust._internal.render.include_guard import include_guard_scope
        from djust.templatetags.live_tags import active_parent_view

        from djust.templatetags.live_tags import _child_source_with_named_includes

        # #4265: a relative ``{% include "./x.html" %}`` is named against the child's file, as
        # the allowlist walker below needs (neither entry has an origin).
        template_str = _child_source_with_named_includes(child_view, child_view.get_template())
        engine = engines["django"] if "django" in engines else list(engines.all())[0]
        tmpl = engine.from_string(template_str)
        # Django's engine renders this; the template-call guard (#3880) is applied here.
        from djust._internal.render.dj_model_bindings import record_bindings

        with active_parent_view(child_view), include_guard_scope(), record_bindings() as bindings:
            html = tmpl.render(context)
        # Record the child's dj-model auto-allowlist from ITS own TEMPLATE
        # SOURCE — child update_model events gate against the child's
        # _dj_model_fields, and this is the child's only render path (it
        # bypasses render_with_diff). Derived from the Rust template AST
        # (Text-node literals), narrowed to the template-text bindings this
        # render executed, so rendered data never adds a field (#1646).
        if hasattr(child_view, "_record_dj_model_fields_from_source"):
            from djust.utils import get_template_dirs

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
