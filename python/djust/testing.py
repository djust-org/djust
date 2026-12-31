"""
Testing utilities for djust LiveViews.

Provides tools for testing LiveViews without requiring a browser or WebSocket:
- LiveViewTestClient: Send events and assert state without WebSocket
- SnapshotTestMixin: Compare rendered output against stored snapshots
- @performance_test: Ensure handlers meet performance thresholds
- LiveViewSmokeTest: Auto-discover views and run smoke + fuzz tests
- open_live_page / LivePage: a real page GET, then the HTTP fallback POST, a
  WebSocket or an SSE stream carrying its session, user and tab
- live_session / with_live_session: a saved server session (and user) for a
  hand-built communicator, ASGI scope or request

Example usage:
    from djust.testing import LiveViewTestClient, SnapshotTestMixin, performance_test

    class TestCounterView(TestCase, SnapshotTestMixin):
        def test_increment(self):
            client = LiveViewTestClient(CounterView)
            client.mount()

            client.send_event('increment')
            client.assert_state(count=1)

            client.send_event('increment')
            client.assert_state(count=2)

        def test_renders_correctly(self):
            client = LiveViewTestClient(CounterView)
            client.mount(count=5)

            self.assert_html_snapshot('counter_5', client.render())

        @performance_test(max_time_ms=50, max_queries=3)
        def test_fast_handler(self):
            client = LiveViewTestClient(ItemListView)
            client.mount()
            client.send_event('search', query='test')

Automated smoke + fuzz testing:
    from django.test import TestCase
    from djust.testing import LiveViewSmokeTest

    class TestAllViews(TestCase, LiveViewSmokeTest):
        app_label = "crm"       # only test views in this app
        max_queries = 20        # query count threshold per render
        fuzz = True             # send XSS/type payloads to handlers
"""

import functools
import inspect
import os
import re
import time
from dataclasses import dataclass
import uuid as _uuid
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Optional,
    Tuple,
    Type,
)

from django.core.exceptions import PermissionDenied
from django.test import RequestFactory

# Live sessions and real transports for tests of explicit views (#4191).
if TYPE_CHECKING:
    from .live_view import LiveView

from djust._internal.exposure.unsupplied import (  # noqa: F401 - re-exported public API, listed in __all__
    UnsuppliedTemplateNameError,
)
from ._testing_live import (  # re-exported public API, listed in __all__
    LivePage,
    LiveSocket,
    LiveSSE,
    close_live_pages,
    live_session,
    open_live_page,
    with_live_session,
)

__all__ = [
    # Live sessions and real transports (#4191), re-exported from _testing_live.
    "LivePage",
    "LiveSocket",
    "LiveSSE",
    "close_live_pages",
    "live_session",
    "open_live_page",
    "with_live_session",
    # Defined in this module.
    "MountRedirect",
    "NoHandlerFoundError",
    "EventRejectedError",
    "LiveViewTestClient",
    "LiveComponentTestClient",
    "SnapshotTestMixin",
    "performance_test",
    "MockRequest",
    "create_test_view",
    "render_template_string",
    "render_component",
    "assert_all_routed_liveviews_allowlisted",
    "XSS_PAYLOADS",
    "LiveViewSmokeTest",
    "PersistedState",
    "persisted_state",
    "rendered_state",
    # Raised by a render under DJUST_UNSUPPLIED_NAMES = "error" (#4279).
    "UnsuppliedTemplateNameError",
]

if "pytest" in __import__("sys").modules:
    # The autouse cleanup fixture; defined only under pytest (#4191).
    from ._testing_live import djust_live_pages  # noqa: F401 - listed in __all__ below

    __all__.append("djust_live_pages")


def _run_step(view: Any, step: str, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call ``fn`` the way the consumer does, inside its ``sync_turn_wrapper`` step.

    A sync callable runs inside ``DJUST_CONFIG["sync_turn_wrapper"]`` (a
    no-op when none is configured); an ``async def`` one is called as is,
    because the consumer runs it on the loop, unwrapped (``djust.sync_turn``).
    Without this a test of a handler that reads rows runs without the scope the
    socket and the HTTP fallback both provide (#3625).
    """
    from djust._internal.transport.view_hooks import is_async_hook

    if is_async_hook(fn):
        return fn(*args, **kwargs)
    from .sync_turn import run_sync_step

    return run_sync_step(view, step, fn, *args, **kwargs)


def _call_hook(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``call_hook_sync`` that also works inside a running event loop.

    An ``async def`` hook is run to completion by ``async_to_sync``, which
    refuses to run in a thread that already has a running loop (a test written
    as ``async def`` with ``pytest-asyncio``). There the coroutine runs on a
    helper thread with its own loop instead, with the caller's context
    variables, so the hook still runs and nothing is left un-awaited.
    """
    import asyncio

    from djust._internal.transport.view_hooks import call_hook_sync, is_async_hook

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return call_hook_sync(fn, *args, **kwargs)
    if not is_async_hook(fn):
        return call_hook_sync(fn, *args, **kwargs)

    import concurrent.futures
    import contextvars

    async def run() -> Any:
        return await fn(*args, **kwargs)

    context = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(context.run, asyncio.run, run()).result()


def _path_with_query(query_params: Any) -> str:
    """The request path a test mounts at: ``/`` plus the optional query string.

    ``query_params`` is a mapping (a list value is a repeated key) or the query
    string itself, with or without its leading ``?``.
    """
    if not query_params:
        return "/"
    if isinstance(query_params, str):
        text = query_params.lstrip("?")
    else:
        from urllib.parse import urlencode

        text = urlencode(query_params, doseq=True)
    return "/?" + text if text else "/"


class MountRedirect(Exception):
    """Raised by :meth:`LiveViewTestClient.mount` when the view's pre-mount auth
    sends the user to log in, or one of its ``on_mount`` hooks returns a
    redirect URL (#4073).

    Every transport runs the same pre-mount sequence
    (:func:`djust.auth.core.run_pre_mount_auth`) before ``mount()``. For an
    anonymous user on a ``login_required`` (or ``permission_required``) view it
    returns the login URL: the HTTP GET answers a 302 to it and the socket sends
    a ``navigate`` frame, and the view is never mounted. The test client raises
    this instead, with the URL as :attr:`url`, and does not mark the client
    mounted. Pass ``user=`` to :class:`LiveViewTestClient` to mount as a user
    the view admits.
    """

    def __init__(self, url: str) -> None:
        super().__init__(f"pre-mount auth redirected to {url!r}; the view was not mounted")
        self.url = url


def _run_pre_mount_auth(view: Any, request: Any) -> None:
    """The transports' pre-mount sequence, raising where they refuse (#4073).

    Calls :func:`djust.auth.core.run_pre_mount_auth` (or its ``async`` twin for
    a view whose ``check_permissions`` is ``async def``, as the runtime does).
    ``PermissionDenied`` propagates; a redirect verdict raises
    :class:`MountRedirect`.
    """
    from .auth.core import arun_pre_mount_auth, has_async_check_permissions, run_pre_mount_auth

    if has_async_check_permissions(view):
        import asyncio

        from asgiref.sync import async_to_sync

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # no loop in this thread: async_to_sync can run it
        else:
            raise RuntimeError(
                "%s has an async check_permissions(), and LiveViewTestClient.mount() "
                "was called from a running event loop (an async test), where it cannot "
                "await it. Call it from a sync test, or wrap the call: "
                "await sync_to_async(client.mount)(...)." % type(view).__qualname__
            )
        redirect_url = async_to_sync(arun_pre_mount_auth)(view, request)
    else:
        redirect_url = run_pre_mount_auth(view, request)
    if redirect_url:
        raise MountRedirect(redirect_url)


def _tenant_scope() -> Any:
    """Restore the caller's current tenant after the mount, as the runtime does."""
    import contextlib

    try:
        from .tenants.middleware import get_current_tenant, tenant_context
    except ImportError:  # tenants is optional
        return contextlib.nullcontext()

    return tenant_context(get_current_tenant())


def _mount_and_apply_params(
    view: Any,
    request: Any,
    mount_kwargs: Dict[str, Any],
    route_kwargs: Optional[Dict[str, Any]] = None,
    *,
    live: bool = False,
) -> None:
    """Pre-mount auth, ``on_mount`` hooks, then the route, ``mount()``, the params
    hook and the object check; then, for a ``live`` mount, ``connected()``.

    The pre-mount sequence every transport runs (``run_pre_mount_auth``:
    ``login_required``, ``permission_required``, ``check_permissions`` and the
    tenant resolve/bind) runs first, then the view's ``on_mount`` hooks
    (``run_on_mount_hooks``). A refusal raises ``PermissionDenied`` or
    :class:`MountRedirect` (a login redirect, or the URL a hook returned) and
    ``mount()`` never runs (#4073). The tenant it binds is restored when the
    mount returns, as the runtime scopes it.

    A ``live`` mount (the WebSocket/SSE simulation) then enters the connected
    phase the way ``ViewRuntime.dispatch_mount`` does, through
    ``_child_lifecycle.begin_live_connection``, and runs the view's
    ``connected()`` hook before the first render (#4085). An exception from it
    fails the mount as on a transport: the view's ``disconnected()`` runs and the
    exception propagates.
    """
    with _tenant_scope():
        _run_pre_mount_auth(view, request)
        # The ``on_mount`` hooks every transport runs between the auth and
        # ``mount()``, with the mount kwargs; a hook's redirect refuses the mount.
        from .hooks import run_on_mount_hooks

        hook_redirect = run_on_mount_hooks(view, request, **mount_kwargs)
        if hook_redirect:
            raise MountRedirect(hook_redirect)
        _mount_and_apply_params_inner(view, request, mount_kwargs, route_kwargs)
        if live:
            _run_connected(view)


def _run_connected(view: Any) -> None:
    """The runtime's ``connected()`` step for a live mount (#4085).

    The same functions ``ViewRuntime.dispatch_mount`` calls: ``begin_live_connection``
    marks the view (so ``disconnected()`` runs for it) and returns the hook, already
    wrapped in its ``"lifecycle"`` sync-turn step. A failure is handled as the
    runtime's failed mount handles it: ``run_view_disconnected``, then the error.
    """
    from djust._internal.transport.child_lifecycle import (
        begin_live_connection,
        run_view_disconnected,
    )

    hook = begin_live_connection(view)
    if hook is None:
        return
    try:
        _call_hook(hook)
    except Exception:
        run_view_disconnected(view)
        raise


def _mount_and_apply_params_inner(
    view: Any,
    request: Any,
    mount_kwargs: Dict[str, Any],
    route_kwargs: Optional[Dict[str, Any]] = None,
) -> None:
    """Bind the route, ``mount()``, the params hook, the object check: the transports' order.

    The HTTP GET, the socket mount and the fallback POST all call
    ``handle_params`` right after ``mount()``, with an empty dict when the URL
    has no query string. This is the one place the test client does the same,
    through ``mixins.request._run_http_handle_params`` (what the GET calls) and
    so through the shared ``djust._internal.transport.params_form`` decision: a view that declares
    ``params_form`` gets its form here exactly as it does in production (#3706).

    Before ``mount()`` a view that looks its object up from the route
    (``ModelFormMixin``) is handed ``route_kwargs``, as every transport hands it
    its own route's kwargs; after ``handle_params()`` the ADR-017 object check
    runs, and a denial raises ``PermissionDenied`` here where a transport would
    answer 403 or a ``permission_denied`` frame (#3977).
    """
    from djust._internal.transport.view_hooks import call_hook_sync
    from .auth.core import enforce_object_permission
    from .mixins.request import _run_http_handle_params

    # Always bound, as the transports bind it: ``None`` (no route given) leaves the view's
    # route kwargs empty, so a lookup from the route fails closed.
    bind_route = getattr(view, "_djust_bind_route_kwargs", None)
    if callable(bind_route):
        bind_route(route_kwargs)
    call_hook_sync(view.mount, request, **mount_kwargs)
    _run_http_handle_params(view, request)
    enforce_object_permission(view, request)


class NoHandlerFoundError(Exception):
    """Raised by :meth:`LiveViewTestClient.send_event` when no handler exists
    for the requested event name (#2823).

    Matches the production WebSocket consumer's behavior: a missing handler
    is an error, not a silent no-op — so a typo'd or renamed event name in a
    test fails loudly and immediately, instead of returning a
    ``{"success": False, ...}`` envelope nothing inspects. Pass
    ``raise_on_missing=False`` to :meth:`~LiveViewTestClient.send_event` to
    opt back into the envelope-return behavior (e.g. for a test that
    deliberately probes the error-envelope shape).
    """


class EventRejectedError(NoHandlerFoundError):
    """Raised by :meth:`LiveViewTestClient.send_event` when the transports
    refuse the event before any handler runs (#4096): an unsafe event name,
    a method without ``@event_handler``, a server-push or server-only method.

    The check is the transports' own (``websocket_utils._check_event_security``),
    so a test cannot pass for an event the browser cannot send. A subclass of
    :class:`NoHandlerFoundError`: to a browser such a method does not exist
    as an event. ``raise_on_missing=False`` returns the envelope instead, with
    ``error`` set to the transports' answer and ``code="event_rejected"``.
    """


@dataclass(frozen=True)
class PersistedState:
    """What an explicit view would save, by destination (#4280).

    ``server`` is the ``state(persist="server")`` fields and component records (the
    session envelope); ``snapshot`` the ``persist="client"`` fields (the signed
    back-navigation snapshot); ``client`` the ``client=True`` fields (what ``get_state()``
    hands the browser). ``automatic`` is everything automatic state (#4107) saves under a
    public name: the declared ``state()`` fields without ``persist=`` (including
    ``render=False`` ones) and the undeclared public attributes a view set in ``mount()``
    or a handler, encoded as stored;
    ``automatic_private`` its underscore twin and ``automatic_components`` its component
    records. ``automatic_bytes`` is the encoded size of all of it, the figure the
    ``DJUST_AUTOMATIC_STATE_*_KB`` limit and warning use. Values are detached copies.
    """

    server: Dict[str, Any]
    snapshot: Dict[str, Any]
    client: Dict[str, Any]
    automatic: Dict[str, Any]
    automatic_private: Dict[str, Any]
    automatic_components: Dict[str, Any]
    automatic_bytes: int

    @property
    def names(self) -> FrozenSet[str]:
        """Every name saved anywhere: assert a value is absent with ``name not in state.names``."""
        return frozenset().union(
            self.server,
            self.snapshot,
            self.client,
            self.automatic,
            self.automatic_private,
            self.automatic_components,
        )


def persisted_state(view: "LiveView") -> PersistedState:
    """The state an explicit view would persist, split by destination (#4280).

    A read-only projection: it does not touch the session and saves nothing. Use it to
    assert that a value a page only reads (rows loaded for the render, a secret) is in no
    destination: ``assert "secret_rows" not in persisted_state(view).names``. A value
    returned only from ``get_context_data()`` is in none, because it is computed again for
    every render.

    Over its limit the automatic state raises
    ``StateLimitExceeded``, as a save would (but an over-limit ``persist="server"``
    projection raises ``ExposureError``, where a real save drops the component records and
    saves without them); with ``automatic_state = False`` (or
    ``DJUST_AUTOMATIC_STATE = False``) the ``automatic*`` fields are empty and the size 0.
    Calling it spends the once-per-class "large state" / "not saved" notices, so a test that
    calls it first hides them from a later real save in the same process.
    """
    from djust._internal.state import automatic_state as _automatic_state
    from djust._internal.exposure.core import explicit_state_projection

    server = explicit_state_projection(view, "server")
    snapshot = explicit_state_projection(view, "snapshot")
    client = explicit_state_projection(view, "client")
    automatic: Dict[str, Any] = {}
    private: Dict[str, Any] = {}
    components: Dict[str, Any] = {}
    size = 0
    if _automatic_state.saving_enabled(view):
        projection = _automatic_state.project(view)
        automatic = dict(projection.public)
        private = dict(projection.private)
        components = dict(projection.components)
        size = len(projection.text.encode("utf-8"))
    return PersistedState(server, snapshot, client, automatic, private, components, size)


def rendered_state(view: "LiveView") -> Dict[str, Any]:
    """The state the last render handed the template engine (#4291).

    A detached copy of the renderer's state after the last render: every name the template
    could read, as the template reads it. Renders merge into that state (a name a later render
    no longer supplies keeps its last value), so it is the accumulated state, not only what the
    last sync sent (a Model / QuerySet / model list reduced to
    the fields the template names, under explicit exposure). Use it to assert that a render
    hands the template only what it reads, for data minimization:
    ``assert "email" not in rendered_state(view)["person"]``.

    It is not ``view.get_state()``, which under explicit exposure returns only
    ``state(client=True)`` fields, nor :func:`persisted_state`, which is what a save keeps.
    Mutating the returned dict changes nothing in the view.

    Raises:
        RuntimeError: If the view has not rendered yet (no renderer state to read).
    """
    import copy

    rust_view = getattr(view, "_rust_view", None)
    if rust_view is None:
        raise RuntimeError("The view has not rendered yet; call render() first.")
    return copy.deepcopy(dict(rust_view.get_state()))


def _queued_navigation(view: Any) -> List[Dict[str, Any]]:
    """``view``'s queued navigation commands, ``type`` naming the action (the 1.x shape)."""
    queued = getattr(view, "_pending", None)
    if not callable(queued):
        return []
    return [
        {("type" if k == "action" else k): v for k, v in cmd.items()}
        for cmd in queued("navigation")
    ]


class LiveViewTestClient:
    """
    Test LiveViews without a browser or WebSocket connection.

    Provides a simple API for mounting views, sending events, and asserting
    state changes without the complexity of a full WebSocket test setup.

    Usage:
        client = LiveViewTestClient(MyLiveView)
        client.mount(initial_param='value')

        result = client.send_event('my_handler', param1='value')

        client.assert_state(expected_var=expected_value)
        html = client.render()
    """

    def __init__(
        self,
        view_class: Type,
        request_factory: Optional[RequestFactory] = None,
        user: Optional[Any] = None,
    ):
        """
        Initialize the test client.

        Args:
            view_class: The LiveView class to test
            request_factory: Optional Django RequestFactory (creates one if not provided)
            user: Optional user to attach to requests (for authenticated views)
        """
        self.view_class = view_class
        self.request_factory = request_factory or RequestFactory()
        self.user = user
        self.view_instance: Optional[Any] = None
        self.events: List[Dict[str, Any]] = []
        self.patches: List[Any] = []
        self._mounted = False
        # Set by ``LiveViewSmokeTest.test_smoke_event_queries``: when true,
        # ``send_event`` counts the queries of the handler step alone (as the
        # run-time meter does) into ``last_event_queries``. Off otherwise, so an
        # ordinary test pays for no query capture.
        self._measure_event_queries = False
        self.last_event_queries: Optional[int] = None
        # Which branch the last mount() call took — set by mount(), read by
        # tests that want to assert which path was exercised (#2821). None
        # until mount() has been called at least once.
        self.via_websocket: Optional[bool] = None
        # Stable per-test-client synthetic WS session id (#2821). There's no
        # real transport for the test client to proxy a session id from, but
        # the id must stay IDENTICAL across repeated mount() calls on the same
        # client — a same-client remount SHOULD reuse the cache key — and
        # UNIQUE across different clients, because a reconnect is a new
        # connection with a new id in production (`websocket.py` uses
        # ``str(uuid.uuid4())`` per connection).
        #
        # uuid4 rather than ``id(self)``: CPython recycles ``id()``, so a
        # destroyed client's id is handed to a new client, which then collides
        # on the VDOM cache key (``mixins/rust_bridge.py:354``) against whatever
        # the process-wide state backend still holds (#2821 review).
        self._synthetic_ws_session_id = f"testclient-{_uuid.uuid4().hex}"

    def mount(
        self,
        via_websocket: bool = True,
        *,
        query_params: Any = None,
        route_kwargs: Optional[Dict[str, Any]] = None,
        **params: Any,
    ) -> "LiveViewTestClient":
        """
        Initialize the view with optional params.

        By default (``via_websocket=True``) this simulates the WebSocket/SSE
        mount process: the view instance is stamped with the same identity
        attributes the real mount path sets on a live connection —
        ``_websocket_session_id``, ``_websocket_path``,
        ``_websocket_query_string``, ``_djust_mount_view_path`` — mirroring
        ``ViewRuntime.dispatch_mount`` (``runtime.py:2033-2038``). This makes
        WebSocket-only setup code gated on
        ``hasattr(self, "_websocket_session_id")`` (the framework's own
        pattern — see the ``#1612`` guard in ``presence.py``) actually run
        under test (#2821).

        Pass ``via_websocket=False`` to instead exercise the HTTP-prerender
        branch: no WS identity attributes are set, matching a cold HTTP GET
        before any WebSocket connects. Use this when a test specifically
        wants to cover prerender-only behavior.

        Which branch was taken is recorded as ``self.via_websocket`` on the
        client (not on the view instance, so it never leaks into template
        context / ``get_state()``) — a test can assert it explicitly instead
        of the branch being implied.

        Args:
            via_websocket: If True (default), stamp WS-mount identity
                attributes on the view instance before calling its
                ``mount()``. If False, mount as a bare HTTP-prerender view.
            query_params: The URL's query string, for ``handle_params()`` and
                ``request.GET``: a mapping (a list value is a repeated key) or
                the text (``"page=2&tag=a"``). ``mount()`` is followed by
                ``handle_params(params, uri)`` exactly as the HTTP GET and the
                socket mount do it, with an empty dict when this is omitted, and
                through the same ``params_form`` decision (#3706).
            route_kwargs: The kwargs the view's URL route resolves to
                (``{"pk": 3}`` for ``groups/<int:pk>/edit/``). A view that
                looks its object up from the route (``ModelFormMixin``) reads
                them from there, never from ``**params``, so a routed edit
                view is mounted with ``mount(route_kwargs={"pk": 3})``. They
                are bound before ``mount()``, as the transports bind them; they
                are not passed to ``mount()``.
            **params: Parameters to pass to mount() (like URL kwargs)

        Raises:
            MountRedirect: the pre-mount auth every transport runs before
                ``mount()`` sent the user to log in (an anonymous user on a
                ``login_required`` view), or one of the view's ``on_mount``
                hooks returned a redirect URL; ``mount()`` did not run (#4073).
            PermissionDenied: the pre-mount auth refused the user
                (``permission_required``, ``check_permissions``), or the
                object-permission check (ADR-017) that every
                transport runs after ``mount()`` and ``handle_params()`` denied
                the view's object, as it does for a routed ``ModelFormMixin``
                view mounted without ``route_kwargs`` (#3977). A transport
                answers that with a 403 or a ``permission_denied`` frame; the
                client is not marked mounted.

        Returns:
            self for method chaining

        Example:
            client.mount(item_id=123, mode='edit')
            client.mount(via_websocket=False)  # HTTP-prerender branch only
            client.mount(query_params={"page": "2"})  # a params_form view
            client.mount(route_kwargs={"pk": group.pk})  # a routed ModelFormMixin view
        """
        # Create the view instance
        self.view_instance = self.view_class()

        # Create a mock request
        request = self.request_factory.get(_path_with_query(query_params))
        if self.user:
            request.user = self.user
        else:
            from django.contrib.auth.models import AnonymousUser

            request.user = AnonymousUser()

        # Initialize session, honouring settings.SESSION_ENGINE (#2210). A test
        # client that hardcoded the DB store would disagree with the production
        # paths it exists to stand in for.
        from .utils import build_session_for_request

        session = build_session_for_request()
        if session is not None:
            request.session = session

        # Store request on the instance (Django's View.dispatch does this;
        # many LiveViews access self.request in get_context_data etc.)
        self.view_instance.request = request

        if via_websocket:
            # Mirror ViewRuntime.dispatch_mount's identity stamps
            # (runtime.py:2033-2038) BEFORE calling mount() — same order as
            # production, so mount() itself can observe them (#2821).
            self.view_instance._djust_mount_view_path = (
                f"{self.view_class.__module__}.{self.view_class.__qualname__}"
            )
            self.view_instance._websocket_session_id = self._synthetic_ws_session_id
            self.view_instance._websocket_path = request.path
            self.view_instance._websocket_query_string = request.META.get("QUERY_STRING", "")

        self.via_websocket = via_websocket

        # Initialize temporary assigns if the method exists
        if hasattr(self.view_instance, "_initialize_temporary_assigns"):
            self.view_instance._initialize_temporary_assigns()

        # mount(), then handle_params() the way the transports do (#3706)
        try:
            _mount_and_apply_params(
                self.view_instance, request, params, route_kwargs, live=via_websocket
            )
        except Exception:
            self._mounted = False
            raise

        self._mounted = True
        self.events.append(
            {
                "type": "mount",
                "params": params,
                "via_websocket": via_websocket,
                "timestamp": time.time(),
            }
        )

        return self

    def url_change(self, query_params: Any = None) -> "LiveViewTestClient":
        """Send the ``url_change`` frame a ``live_patch`` or a popstate produces.

        Calls ``handle_params(params, uri)`` on the mounted view with the new
        query string, through the same ``params_form`` decision as the real
        transports, so a test can step a view from one URL to another and see a
        bad value become ``params_errors`` and a good one clear it (#3706).

        It runs ``handle_params`` only: the real frame also re-checks object
        permission and re-renders. Two calls with no ``render()`` between them
        count as one mount phase for a ``query_budget``.

        Args:
            query_params: The new query string: a mapping (a list value is a
                repeated key) or the text. Omitted means a URL with none.

        Returns:
            self for method chaining

        Raises:
            RuntimeError: If view not mounted
        """
        self._require_mounted()
        from djust._internal.transport.params_form import run_handle_params_sync
        from .mixins.request import _http_url_params

        request = self.request_factory.get(_path_with_query(query_params))
        run_handle_params_sync(
            self.view_instance, _http_url_params(request), request.get_full_path()
        )
        self.events.append({"type": "url_change", "params": query_params, "timestamp": time.time()})
        return self

    def send_event(
        self, event_name: str, raise_on_missing: bool = True, **params: Any
    ) -> Dict[str, Any]:
        """
        Send an event and return the result.

        This calls the event handler method directly, similar to how the
        WebSocket consumer would call it.

        Args:
            event_name: Name of the event handler method
            raise_on_missing: If True (default), raise
                :class:`NoHandlerFoundError` when no handler exists for
                ``event_name`` — matches the production WebSocket consumer,
                where a missing handler is an error frame, not a silent
                no-op (#2823). Pass False to get the old
                ``{"success": False, ...}`` envelope-return behavior, e.g.
                for a test that deliberately probes the error-envelope
                shape. The same applies to an event the transports refuse
                before any handler runs, such as a method without
                ``@event_handler`` (:class:`EventRejectedError`, #4096).
            **params: Parameters to pass to the handler

        Returns:
            Dict with:
                - 'success': bool
                - 'error': Optional error message
                - 'state_before': State snapshot before event
                - 'state_after': State snapshot after event
                - 'duration_ms': Handler execution time

        Raises:
            RuntimeError: If view not mounted
            NoHandlerFoundError: If no handler is found for ``event_name``
                and ``raise_on_missing`` is True (the default).
            EventRejectedError: If the transports refuse the event (an
                undecorated method, a
                server-push method, an unsafe name) and ``raise_on_missing``
                is True.

        Example:
            result = client.send_event('search', query='test', page=1)
            assert result['success']

            # A typo'd/renamed handler raises by default:
            with pytest.raises(NoHandlerFoundError):
                client.send_event('serach')

            # Opt back into the envelope to inspect the error shape:
            result = client.send_event('serach', raise_on_missing=False)
            assert result['success'] is False
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")

        self.last_event_queries = None
        # Capture state before
        state_before = self.get_state()

        from .security.event_guard import is_safe_event_name
        from .websocket_utils import _check_event_security, _safe_error

        # The transports' checks, in the transports' order
        # (``websocket_utils._validate_event_security``, #4096): the event name,
        # the handler lookup, the event-security policy, then the handler's
        # @rate_limit and the permission gates below.
        if not is_safe_event_name(event_name):
            return self._rejected(
                event_name,
                params,
                state_before,
                raise_on_missing,
                detail="Blocked unsafe event name: %s" % event_name,
                answer=_safe_error("Blocked unsafe event name: %s" % event_name),
            )

        # Get the handler
        handler = getattr(self.view_instance, event_name, None)
        from .decorators import is_push_only

        if is_push_only(self.view_instance, event_name, handler):
            # A @push_handler method is refused to a browser as if it did not
            # exist (#3002); use send_push() to exercise it.
            handler = None
        if not handler or not callable(handler):
            from .websocket_utils import _format_handler_not_found_error

            error_msg = _format_handler_not_found_error(self.view_instance, event_name)
            if raise_on_missing:
                raise NoHandlerFoundError(error_msg)
            return {
                "success": False,
                "error": error_msg,
                "state_before": state_before,
                "state_after": state_before,
                "duration_ms": 0,
            }

        security_error = _check_event_security(handler, self.view_instance, event_name)
        if security_error:
            return self._rejected(
                event_name,
                params,
                state_before,
                raise_on_missing,
                detail=security_error,
                answer=_safe_error(security_error),
            )

        # The handler's @rate_limit, before the permission gates as in the
        # transports' _validate_event_security (#4085): the shared per-caller
        # store through the same helper the page-POST fallback and the HTTP API
        # call, so the budget is per caller (user, anonymous session or IP)
        # across clients, and a refused event does not run.
        from .rate_limit import http_handler_rate_check

        if not http_handler_rate_check(
            getattr(self.view_instance, "request", None), self.view_instance, event_name, handler
        ):
            refusal = "Rate limit exceeded"
            self.events.append(
                {
                    "type": "event",
                    "name": event_name,
                    "params": params,
                    "timestamp": time.time(),
                    "duration_ms": 0,
                    "error": refusal,
                    "code": "rate_limited",
                }
            )
            return {
                "success": False,
                "error": refusal,
                "code": "rate_limited",
                "state_before": state_before,
                "state_after": state_before,
                "duration_ms": 0,
            }

        # Run the consumer's authorization gates, so a test of a gated handler
        # can fail (#3094): handler-level @permission_required, then the
        # per-event object-permission re-check.
        denial = self._authorization_denial(handler)
        if denial is not None:
            self.events.append(
                {
                    "type": "event",
                    "name": event_name,
                    "params": params,
                    "timestamp": time.time(),
                    "duration_ms": 0,
                    "error": denial,
                    "code": "permission_denied",
                }
            )
            return {
                "success": False,
                "error": denial,
                "code": "permission_denied",
                "state_before": state_before,
                "state_after": state_before,
                "duration_ms": 0,
            }

        # Apply type coercion if available
        from .validation import validate_handler_params, validated_call_arguments

        validation = validate_handler_params(handler, params, event_name)
        if not validation["valid"]:
            # The transports' invalid-parameter answer: the error and its
            # ``validation_details``. The handler did not run.
            return {
                "success": False,
                "error": validation["error"],
                "validation_details": {
                    "expected_params": validation["expected"],
                    "provided_params": validation["provided"],
                    "missing_params": validation.get("missing", []),
                    "field_errors": validation.get("field_errors", {}),
                    "type_errors": validation["type_errors"],
                },
                "state_before": state_before,
                "state_after": state_before,
                "duration_ms": 0,
            }

        coerced_params = validation["coerced_params"]
        call_args, call_kwargs = validated_call_arguments(validation)

        # Execute handler
        start_time = time.perf_counter()
        error = None
        try:
            if self._measure_event_queries:
                from django.db import connection
                from django.test.utils import CaptureQueriesContext

                with CaptureQueriesContext(connection) as captured:
                    try:
                        _run_step(self.view_instance, "event", handler, *call_args, **call_kwargs)
                    finally:
                        self.last_event_queries = len(captured)
            else:
                _run_step(self.view_instance, "event", handler, *call_args, **call_kwargs)
        except Exception as e:
            error = str(e)

        duration_ms = (time.perf_counter() - start_time) * 1000

        # Capture state after
        state_after = self.get_state()

        # Record event
        event_record = {
            "type": "event",
            "name": event_name,
            "params": params,
            "coerced_params": coerced_params,
            "timestamp": time.time(),
            "duration_ms": duration_ms,
            "error": error,
        }
        self.events.append(event_record)

        return {
            "success": error is None,
            "error": error,
            "state_before": state_before,
            "state_after": state_after,
            "duration_ms": duration_ms,
        }

    def _rejected(
        self,
        event_name: str,
        params: Dict[str, Any],
        state_before: Dict[str, Any],
        raise_on_missing: bool,
        *,
        detail: str,
        answer: str,
    ) -> Dict[str, Any]:
        """An event the transports refuse before any handler runs (#4096).

        ``answer`` is what the transports send (generic outside ``DEBUG``);
        ``detail`` is the reason, which the exception carries.
        """
        self.events.append(
            {
                "type": "event",
                "name": event_name,
                "params": params,
                "timestamp": time.time(),
                "duration_ms": 0,
                "error": answer,
                "code": "event_rejected",
            }
        )
        if raise_on_missing:
            raise EventRejectedError(detail)
        return {
            "success": False,
            "error": answer,
            "detail": detail,
            "code": "event_rejected",
            "state_before": state_before,
            "state_after": state_before,
            "duration_ms": 0,
        }

    def send_push(
        self,
        handler: Optional[str] = None,
        *,
        state: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Deliver a server push to the mounted view, as ``push_to_view`` does.

        Applies ``state`` and calls ``handler`` through the consumer's own
        allowlist (``handle_*``, ``@event_handler`` or ``@push_handler``), so a
        name the consumer would block fails here too. Like production, it runs
        no permission or rate-limit check. This is how to test a
        ``@push_handler`` method: :meth:`send_event` refuses it, as a browser
        is refused.

        Returns the same envelope as :meth:`send_event`. ``success`` is False
        with an ``error`` when the handler is blocked or raises.
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")

        from .websocket import LiveViewConsumer

        state_before = self.get_state()
        error: Optional[str] = None
        start_time = time.perf_counter()
        try:
            hook = LiveViewConsumer._prepare_server_push(
                self.view_instance, {"state": state, "handler": handler, "payload": payload}
            )
            if handler and hook is None:
                error = "Push handler %r is not callable by server push" % handler
            elif hook is not None:
                handler_fn, kwargs = hook
                # As the consumer's ``call_hook``: the ``hook`` step, and an
                # ``async def`` push handler runs to completion.
                _call_hook(handler_fn, **kwargs)
        except Exception as e:
            error = str(e)
        duration_ms = (time.perf_counter() - start_time) * 1000
        state_after = self.get_state()
        self.events.append(
            {
                "type": "push",
                "name": handler,
                "params": payload or {},
                "timestamp": time.time(),
                "duration_ms": duration_ms,
                "error": error,
            }
        )
        return {
            "success": error is None,
            "error": error,
            "state_before": state_before,
            "state_after": state_after,
            "duration_ms": duration_ms,
        }

    def _authorization_denial(self, handler: Any) -> Optional[str]:
        """The consumer's error message if it would refuse ``handler``, else None.

        Mirrors ``websocket_utils._validate_event_security``: a handler with
        ``@permission_required`` and no request is denied, a user without the
        permission is denied, and a view that overrides ``get_object`` has its
        object permission re-checked on every event, failing closed.
        """

        from .auth import check_handler_permission
        from .auth.core import _has_custom_get_object, check_object_permission_for_event

        view = self.view_instance
        request = getattr(view, "request", None)
        if getattr(handler, "_djust_decorators", {}).get("permission_required") and not request:
            return "Permission denied"
        if request and not check_handler_permission(handler, request):
            return "Permission denied"
        if request is None:
            return "Access denied for this object." if _has_custom_get_object(view) else None
        try:
            check_object_permission_for_event(view, request, handler)
        except PermissionDenied:
            return "Access denied for this object."
        except Exception:  # noqa: BLE001 — fail closed, as the consumer does
            return "Access denied for this object."
        return None

    def get_state(self) -> Dict[str, Any]:
        """
        Get the view's state: the values the view itself holds.

        Every public (non-underscore) attribute the view's own code defines
        or sets: declared ``state()`` fields, attributes set in ``mount()`` or
        a handler, and class attributes of the view's own classes. Names the
        framework defines are not the view's state and are left out (#4096):
        the attributes ``LiveView.__init__`` sets, the per-request and
        configuration attributes change detection ignores (``request``,
        ``exposure_policy``, ...), and the class attributes of djust's own
        classes (``template``, ``login_required``, ...), even when the view
        gives one its own value. This is the set of names change detection compares to
        decide whether a turn renders (``websocket._snapshot_assigns``), with
        declared fields under their own names.

        This is not the template context. Under explicit exposure (the
        default) the template gets the declared ``state()`` fields and what
        ``get_context_data()`` returns; read that with
        ``view_instance.get_context_data()``.

        Returns:
            Dict of variable names to values
        """
        if not self.view_instance:
            return {}

        from ._framework_code import is_djust_production_module
        from .change_detection import CHANGE_DETECTION_IGNORED

        view = self.view_instance
        framework_names = set(CHANGE_DETECTION_IGNORED)
        framework_names.update(getattr(view, "_framework_attrs", ()))
        for klass in type(view).__mro__:
            if klass is object or is_djust_production_module(
                getattr(klass, "__module__", "") or ""
            ):
                framework_names.update(vars(klass))

        state = {}
        for name in dir(view):
            if name.startswith("_") or name in framework_names:
                continue

            # Skip methods and properties from the class
            cls_attr = getattr(type(view), name, None)
            if callable(cls_attr) or isinstance(cls_attr, property):
                continue

            try:
                value = getattr(view, name)
                # Skip callables (methods)
                if callable(value):
                    continue
                state[name] = value
            except AttributeError:
                # Property may raise AttributeError if dependencies aren't set
                pass

        return state

    def persisted_state(self) -> PersistedState:
        """What the mounted view would persist, by destination (see :func:`persisted_state`).

        Raises:
            RuntimeError: If view not mounted
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")
        return persisted_state(self.view_instance)

    def rendered_state(self) -> Dict[str, Any]:
        """What the last render handed the template engine (see :func:`rendered_state`).

        Raises:
            RuntimeError: If view not mounted, or not rendered yet
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")
        return rendered_state(self.view_instance)

    def render(self, engine: str = "rust") -> str:
        """
        Get current rendered HTML.

        Args:
            engine: Which rendering engine to use:
                - "rust" (default): Use the Rust template engine via the view's
                  own render() path — same as production WebSocket rendering.
                - "django": Use Django's template engine (useful for views that
                  rely on Django-only template features).

        Returns:
            The rendered HTML string

        Raises:
            RuntimeError: If view not mounted
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")

        if engine == "rust":
            # Use the view's own render() method — this goes through:
            # _initialize_rust_view() → _sync_state_to_rust() → _rust_view.render()
            # Same code path as production WebSocket rendering.
            request = getattr(self.view_instance, "request", None)
            return str(self.view_instance.render(request))

        # Django fallback
        from .sync_turn import run_sync_step

        context = run_sync_step(self.view_instance, "render", self.view_instance.get_context_data)

        from django.template.loader import get_template

        template_name = getattr(self.view_instance, "template_name", None)
        if not template_name:
            raise RuntimeError(f"View {self.view_class.__name__} has no template_name")

        from djust._internal.render.include_guard import include_guard_scope

        template = get_template(template_name)
        with include_guard_scope():
            return str(template.render(context))

    def render_with_patches(self) -> tuple:
        """Render and return ``(html, patches_list, version)`` for VDOM-diff
        assertions in tests.

        Wraps ``view_instance.render_with_diff()`` and parses the JSON patches
        into a Python list (empty list when no patches were produced).

        Each call advances the diff baseline — i.e., the second call returns
        patches relative to the first. The typical pattern for a "noop event
        produces zero patches" assertion is:

        .. code-block:: python

            client.render_with_patches()              # baseline
            client.send_event("noop")                  # mutate
            _, patches, _ = client.render_with_patches()
            assert patches == []

        Returns:
            ``(html, patches_list, version)`` where ``patches_list`` is a
            ``list[dict]`` (empty when no patches), parsed from the Rust
            view's diff JSON.

        Raises:
            RuntimeError: If view not mounted.
        """
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")

        request = getattr(self.view_instance, "request", None)
        html, patches_json, version = self.view_instance.render_with_diff(request)
        if patches_json:
            import json as _json

            patches_list = _json.loads(patches_json)
        else:
            patches_list = []
        return (html, patches_list, version)

    def _build_mounted_instance(self, **mount_kwargs: Any) -> Any:
        """Construct + mount a FRESH view instance with a fresh request/session.

        Mirrors :meth:`mount` but returns a standalone instance instead of
        storing it on ``self`` — used by parity checks that must compare two
        independent instances (as production does: one for the HTTP request,
        one for the WebSocket mount).
        """
        from django.contrib.auth.models import AnonymousUser

        from .utils import build_session_for_request

        instance = self.view_class()
        request = self.request_factory.get("/")
        request.user = self.user or AnonymousUser()
        session = build_session_for_request()
        if session is not None:
            request.session = session
        instance.request = request
        # Stamp the same WS-mount identity attributes mount() does, so this
        # really is the "WebSocket-mount-shaped instance" its callers assume
        # (#2821 review). Without them the ws side of
        # ``assert_http_ws_djid_parity`` rendered through the HTTP cache branch
        # and could never catch a WS-branch dj-id drift.
        instance._djust_mount_view_path = (
            f"{self.view_class.__module__}.{self.view_class.__qualname__}"
        )
        instance._websocket_session_id = f"testclient-{_uuid.uuid4().hex}"
        instance._websocket_path = request.path
        instance._websocket_query_string = request.META.get("QUERY_STRING", "")
        if hasattr(instance, "_initialize_temporary_assigns"):
            instance._initialize_temporary_assigns()
        _mount_and_apply_params(instance, request, mount_kwargs)
        return instance

    @staticmethod
    def _djroot_djids(html: str) -> list:
        """Extract the ordered ``dj-id`` sequence from the ``dj-root`` subtree."""
        # The renderer's own root detection (#2892, #3031): any element,
        # attribute names only, dj-view as the fallback for an auto-inferred root.
        from djust._rust import root_element_span

        span = root_element_span(html)
        subtree = html[span[0] :] if span is not None else html
        return re.findall(r'dj-id="([^"]+)"', subtree)

    def assert_http_ws_djid_parity(self, **mount_kwargs: Any) -> list:
        """Assert the HTTP-GET and WebSocket-mount render paths assign the same
        ``dj-id`` baseline for this view (#1642).

        In production the initial HTTP ``GET`` renders the DOM the browser holds
        (``render_full_template``) and then establishes a VDOM baseline
        (``render_with_diff``); a *separate* instance handles the WebSocket
        mount and establishes its OWN baseline via ``render_with_diff``. The
        first WS event diffs against that baseline and ships patches keyed by
        ``dj-id``. If the two baselines assign divergent ``dj-id``s, the first
        event's patches miss ``d``-resolution and fall back to path traversal —
        the ``getNodeByPath → null`` failure shape investigated in #1641.

        This builds two independent instances (HTTP-shaped and WS-shaped),
        exercises ``render_full_template`` on the HTTP one (so the real
        initial-page path runs), and asserts the two ``render_with_diff``
        baselines carry an identical ordered ``dj-id`` sequence in the
        ``dj-root`` subtree. Returns that sequence.

        Note: the server's initial HTML carries no ``dj-id`` attributes on the
        ``dj-root`` content (they are stamped during diffing and by the client
        on load); the load-bearing invariant this pins is that the diff-time
        assignment is identical across the two independent instances. The
        #1370 fix made ``render_full_template`` reuse the same Rust view the WS
        path diffs, which is what keeps these aligned — this harness locks that
        against regression.
        """
        # HTTP-GET-shaped instance: render the browser DOM, then the baseline.
        http = self._build_mounted_instance(**mount_kwargs)
        http.get_template()
        http.render_full_template(http.request)  # exercise the real initial-page path
        http_html, _, _ = http.render_with_diff(http.request)
        http_ids = self._djroot_djids(http_html)

        # WebSocket-mount-shaped instance: independent baseline.
        ws = self._build_mounted_instance(**mount_kwargs)
        ws.get_template()
        ws_html, _, _ = ws.render_with_diff(ws.request)
        ws_ids = self._djroot_djids(ws_html)

        assert http_ids == ws_ids, (
            "HTTP-GET vs WebSocket-mount dj-id divergence for "
            f"{self.view_class.__name__} (#1641/#1642): the two render paths "
            f"assign different dj-id baselines, so the first WS event's patches "
            f"would miss d-resolution and fall back to path traversal.\n"
            f"  HTTP baseline: {http_ids}\n  WS   baseline: {ws_ids}"
        )
        return http_ids

    def assert_allowlisted(self) -> None:
        """Assert this view's path is permitted by ``LIVEVIEW_ALLOWED_MODULES``.

        The WebSocket mount path rejects any view whose path isn't allowlisted,
        after which the client silently degrades to full-page HTTP re-renders —
        a misconfiguration ``mount()`` does NOT surface (it just instantiates
        the class), so a URL-routed view can be 100% green in the unit suite yet
        broken in the browser (#1674). Call this in a test to fail fast on the
        gap (pairs with the ``djust.V005`` system check, which now also walks
        URL-routed views).

        Asks the runtime enforcement itself
        (``djust.security.mount.is_view_path_allowed``): a NON-empty allowlist
        is required, and an entry permits a module on a dotted-segment boundary
        (``"myapp"`` admits ``myapp.views`` but not ``myapp_docs.views``, #3994).
        An unset or empty allowlist means allow-all, so this is a no-op in that
        case.

        Raises:
            AssertionError: If the allowlist is non-empty and the WebSocket
                mount would refuse this view's path.
        """
        from django.conf import settings

        from djust.security.mount import is_view_path_allowed

        allowed = getattr(settings, "LIVEVIEW_ALLOWED_MODULES", None)
        if not allowed:
            return
        module = getattr(self.view_class, "__module__", "") or ""
        view_path = f"{module}.{getattr(self.view_class, '__name__', '')}"
        if not is_view_path_allowed(view_path):
            raise AssertionError(
                f"{self.view_class.__name__}'s module '{module}' is not permitted "
                f"by LIVEVIEW_ALLOWED_MODULES {list(allowed)} — its WebSocket mount "
                f"would be rejected and events would silently fall back to "
                f"full-page HTTP re-renders. Add '{module}' (or a prefix) to "
                f"LIVEVIEW_ALLOWED_MODULES in settings (#1674)."
            )

    def assert_state(self, **expected: Any) -> None:
        """
        Assert state variables match expected values.

        Args:
            **expected: Expected variable names and values

        Raises:
            AssertionError: If any value doesn't match

        Example:
            client.assert_state(count=5, items=['a', 'b', 'c'])
        """
        actual_state = self.get_state()

        for name, expected_value in expected.items():
            if name not in actual_state:
                raise AssertionError(
                    f"State variable '{name}' not found. Available: {list(actual_state.keys())}"
                )

            actual_value = actual_state[name]
            if actual_value != expected_value:
                raise AssertionError(
                    f"State variable '{name}': expected {expected_value!r}, got {actual_value!r}"
                )

    def assert_state_contains(self, **expected: Any) -> None:
        """
        Assert state variables contain expected values (for collections).

        Args:
            **expected: Variable names and values that should be contained

        Raises:
            AssertionError: If any value is not contained

        Example:
            client.assert_state_contains(items='new_item')
        """
        actual_state = self.get_state()

        for name, expected_value in expected.items():
            if name not in actual_state:
                raise AssertionError(
                    f"State variable '{name}' not found. Available: {list(actual_state.keys())}"
                )

            actual_value = actual_state[name]
            if expected_value not in actual_value:
                raise AssertionError(
                    f"State variable '{name}': expected to contain {expected_value!r}, "
                    f"got {actual_value!r}"
                )

    def get_event_history(self) -> List[Dict[str, Any]]:
        """
        Get the list of events that were sent during this test.

        Returns:
            List of event records with type, name, params, timing, etc.
        """
        return self.events.copy()

    # ========================================================================
    # v0.5.1 — Phoenix LiveViewTest parity assertions
    # ========================================================================

    def assert_push_event(
        self,
        event_name: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Verify that at least one queued ``push_event`` matches this name.

        Searches the view's queued push events (populated by
        :meth:`PushEventMixin.push_event`). If ``params`` is given, the stored
        payload must be a superset of it (extra keys are allowed — matches
        are subset-based so tests are resilient to later payload additions).

        Args:
            event_name: Name passed to ``self.push_event(...)`` in the handler.
            params: Optional payload subset to match. ``None`` skips payload check.

        Raises:
            AssertionError: No matching push event queued.
            RuntimeError: View not mounted.

        Example::

            client.send_event("save")
            client.assert_push_event("flash", {"type": "success"})
        """
        self._require_mounted()
        queued = getattr(self.view_instance, "_pending", None)
        pending = [
            (p["event"], p["payload"]) for p in (queued("push_event") if callable(queued) else [])
        ]
        for name, payload in pending:
            if name != event_name:
                continue
            if params is None:
                return
            if all(payload.get(k) == v for k, v in params.items()):
                return
        available = ", ".join(n for n, _ in pending) or "(none)"
        raise AssertionError(
            f"Expected push_event({event_name!r}{', ' + repr(params) if params else ''}) "
            f"but handler queued: {available}"
        )

    def assert_patch(
        self,
        path: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Verify the handler queued a :meth:`live_patch` navigation.

        Args:
            path: Optional URL path to match. ``None`` matches any patch.
            params: Optional query-param subset to match against ``nav["params"]``.

        Raises:
            AssertionError: No matching live_patch queued.
        """
        self._require_mounted()
        nav = _queued_navigation(self.view_instance)
        patches = [n for n in nav if n.get("type") == "live_patch"]
        if not patches:
            raise AssertionError(
                f"Expected a live_patch, but the handler queued: "
                f"{[n.get('type') for n in nav] or '(no navigation)'}"
            )
        for p in patches:
            if path is not None and p.get("path") != path:
                continue
            if params is not None:
                p_params = p.get("params") or {}
                if not all(p_params.get(k) == v for k, v in params.items()):
                    continue
            return
        raise AssertionError(
            f"Expected live_patch(path={path!r}, params={params!r}) but got: {patches}"
        )

    def assert_redirect(
        self,
        path: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Verify the handler queued a :meth:`live_redirect` navigation.

        See :meth:`assert_patch` for args/behavior — identical shape, different
        navigation type.
        """
        self._require_mounted()
        nav = _queued_navigation(self.view_instance)
        redirects = [n for n in nav if n.get("type") == "live_redirect"]
        if not redirects:
            raise AssertionError(
                f"Expected a live_redirect, but the handler queued: "
                f"{[n.get('type') for n in nav] or '(no navigation)'}"
            )
        for r in redirects:
            if path is not None and r.get("path") != path:
                continue
            if params is not None:
                r_params = r.get("params") or {}
                if not all(r_params.get(k) == v for k, v in params.items()):
                    continue
            return
        raise AssertionError(
            f"Expected live_redirect(path={path!r}, params={params!r}) but got: {redirects}"
        )

    def render_async(self) -> None:
        """Synchronously run any pending ``start_async`` / ``assign_async`` tasks.

        The production WS consumer runs these tasks after the handler returns,
        calling ``view.handle_async_result(name, result=, error=)`` when each
        one completes (success path) or raises (error path). In unit tests we
        drain the same way inline so subsequent assertions see the results and
        any handle_async_result state mutations.

        Each task's ``(callback, args, kwargs)`` tuple is called in declaration
        order. On success, ``handle_async_result(name, result=result, error=None)``
        is invoked if the view defines it. On exception, the exception is caught,
        ``handle_async_result(name, result=None, error=exc)`` is called if
        defined, and then the exception is re-raised so test authors see the
        real failure rather than silent skips — unless a ``handle_async_result``
        swallowed the error (common pattern: "if error: self.error = str(error)"),
        in which case the test proceeds with whatever state mutation the callback
        applied.

        Async callbacks are driven via ``asgiref.sync.async_to_sync``.

        Raises:
            RuntimeError: View not mounted.
        """
        self._require_mounted()
        assert self.view_instance is not None  # narrowed by _require_mounted
        tasks = getattr(self.view_instance, "_async_tasks", None)
        if not tasks:
            return
        from asgiref.sync import async_to_sync

        # Drain so tasks re-queued by their callbacks are visible to the next
        # render_async() call (matches the production consumer semantics).
        pending = list(tasks.items())
        self.view_instance._async_tasks = {}
        has_handler = hasattr(self.view_instance, "handle_async_result")
        for name, (callback, args, kwargs) in pending:
            try:
                # The ``async`` step, as ``run_async_callback`` enters it.
                result = _run_step(self.view_instance, "async", callback, *args, **kwargs)
                if inspect.iscoroutine(result):
                    result = async_to_sync(_await_coro)(result)
            except Exception as exc:
                # Mirror the production consumer: give handle_async_result a
                # chance to react before the exception propagates. If the
                # handler chooses to swallow the exception (e.g. set an error
                # attribute on the view), the test sees that state.
                if has_handler:
                    _run_step(
                        self.view_instance,
                        "async",
                        self.view_instance.handle_async_result,
                        name,
                        result=None,
                        error=exc,
                    )
                raise
            else:
                # Success path: invoke handle_async_result so tests see the
                # same post-callback state that a WS client would see.
                if has_handler:
                    _run_step(
                        self.view_instance,
                        "async",
                        self.view_instance.handle_async_result,
                        name,
                        result=result,
                        error=None,
                    )

    def follow_redirect(self) -> "LiveViewTestClient":
        """After a handler queued a ``live_redirect``, mount the destination.

        Resolves the queued redirect path against Django's URL resolver, finds
        the target ``LiveView`` class, and returns a fresh
        :class:`LiveViewTestClient` mounted on it. Query params from the
        redirect become mount kwargs.

        Returns:
            A new ``LiveViewTestClient`` pointed at the destination view.

        Raises:
            AssertionError: No redirect was queued, more than one redirect
                was queued (ambiguous intent — a handler that fires multiple
                ``live_redirect`` calls is almost always a bug; make the
                precedence explicit by fixing the handler rather than
                silently picking the last one), or the URL resolves to a
                non-LiveView view.
        """
        self._require_mounted()
        nav = _queued_navigation(self.view_instance)
        redirects = [n for n in nav if n.get("type") == "live_redirect"]
        if not redirects:
            raise AssertionError(
                "Expected a live_redirect to follow, but the handler queued no redirect."
            )
        if len(redirects) > 1:
            queued_paths = [r.get("path", "?") for r in redirects]
            raise AssertionError(
                f"follow_redirect: handler queued {len(redirects)} live_redirects "
                f"(paths: {queued_paths!r}) — refusing to pick silently. "
                f"A handler should fire at most one live_redirect per event; "
                f"fix the handler or assert the intended precedence explicitly "
                f"in the test."
            )
        target = redirects[0]
        from django.urls import resolve

        match = resolve(target["path"])
        view_cls = getattr(match.func, "view_class", None) or match.func
        # Guard: the destination must actually be a LiveView. Without this,
        # ``client.mount()`` would explode with a confusing traceback.
        from djust.live_view import LiveView

        if not (isinstance(view_cls, type) and issubclass(view_cls, LiveView)):
            raise AssertionError(
                f"follow_redirect: {target['path']!r} resolves to {view_cls!r} which "
                f"is not a LiveView subclass. The test client can only follow "
                f"redirects to LiveView destinations."
            )
        client = LiveViewTestClient(view_cls, user=self.user)
        mount_params = dict(target.get("params") or {})
        mount_params.update(match.kwargs)
        client.mount(route_kwargs=dict(match.kwargs), **mount_params)
        return client

    def assert_stream_insert(
        self,
        stream_name: str,
        item: Optional[Any] = None,
    ) -> None:
        """Verify the handler queued a ``stream_insert`` for ``stream_name``.

        Args:
            stream_name: The stream name passed to :meth:`stream_insert`.
            item: Optional item to match (subset-match on dict keys if item
                is a dict; equality otherwise).

        Raises:
            AssertionError: No matching stream op queued.
        """
        self._require_mounted()
        ops = getattr(self.view_instance, "_stream_operations", [])
        inserts = [
            o for o in ops if o.get("type") == "stream_insert" and o.get("stream") == stream_name
        ]
        if not inserts:
            available = sorted({o.get("stream") for o in ops if o.get("type") == "stream_insert"})
            raise AssertionError(
                f"Expected stream_insert on {stream_name!r}, "
                f"but inserts were queued on: {available or '(none)'}"
            )
        if item is None:
            return
        # The op dict only stores metadata (dom_id, position); the actual item
        # lives in ``view_instance._streams[stream_name]``. Walk the stream's
        # items to match.
        streams = getattr(self.view_instance, "_streams", {})
        stream_obj = streams.get(stream_name)
        stream_items = list(getattr(stream_obj, "items", ())) if stream_obj else []
        for stored in stream_items:
            if isinstance(item, dict) and isinstance(stored, dict):
                if all(stored.get(k) == v for k, v in item.items()):
                    return
            elif stored == item:
                return
        raise AssertionError(
            f"Expected stream_insert({stream_name!r}, {item!r}) but stream contains: {stream_items}"
        )

    def trigger_info(self, message: Any) -> Dict[str, Any]:
        """Synthetically deliver a ``handle_info`` message to the view.

        Lets tests exercise ``pg_notify`` / pubsub handlers without standing
        up real backend infrastructure. Every LiveView inherits a no-op
        ``handle_info`` default from :class:`NotificationMixin`, so calling
        this on a view that hasn't overridden it returns success with no
        state change — the assertion job belongs to the test author.

        Args:
            message: The payload to pass. Typically a dict of the shape
                ``{"type": "db_notify", "channel": "...", "payload": {...}}``.

        Returns:
            Dict with ``state_before`` / ``state_after`` / ``duration_ms`` /
            ``error`` — same shape as :meth:`send_event`.

        Raises:
            RuntimeError: View not mounted.
        """
        self._require_mounted()
        handler = getattr(self.view_instance, "handle_info", None)
        if not callable(handler):  # defensive — NotificationMixin always provides it
            raise AttributeError(
                f"{type(self.view_instance).__name__} does not define handle_info()."
            )
        state_before = self.get_state()
        start_time = time.perf_counter()
        error = None
        try:
            # As the consumer's ``call_hook``: the ``hook`` step.
            _call_hook(handler, message)
        except Exception as exc:
            error = str(exc)
        duration_ms = (time.perf_counter() - start_time) * 1000
        state_after = self.get_state()
        self.events.append(
            {
                "type": "handle_info",
                "message": message,
                "timestamp": time.time(),
                "duration_ms": duration_ms,
                "error": error,
            }
        )
        return {
            "success": error is None,
            "error": error,
            "state_before": state_before,
            "state_after": state_after,
            "duration_ms": duration_ms,
        }

    def _require_mounted(self) -> None:
        if not self._mounted or not self.view_instance:
            raise RuntimeError("View not mounted. Call client.mount() first.")


async def _await_coro(coro: Any) -> Any:
    """Helper for ``render_async`` — awaits a coroutine under async_to_sync."""
    return await coro


class LiveComponentTestClient:
    """Test a :class:`~djust.components.base.LiveComponent` in isolation.

    The component counterpart to :class:`LiveViewTestClient`. A component
    cannot be mounted through ``LiveViewTestClient`` — it has no view, no
    template_name dispatch and no URL — so testing one previously meant
    wrapping it in a throwaway parent view.

    Like its view counterpart, this calls the component's own methods
    directly rather than routing through the WebSocket consumer. That makes
    it fast and deterministic, and it means ``@event_handler`` metadata is
    *not* enforced here: a handler that the real consumer would reject as
    undecorated will still run. Use ``LiveViewTestClient.send_event`` when
    the routing contract itself is what you are testing.

    Example:
        client = LiveComponentTestClient(StarRating).mount(value=3, max=5)
        client.send_event("hover_star", n=4)
        assert client.get_state()["hover"] == 4
    """

    def __init__(self, component_class: Type[Any]) -> None:
        self.component_class = component_class
        self.component: Optional[Any] = None
        self.events: List[Dict[str, Any]] = []

    def mount(self, **props: Any) -> "LiveComponentTestClient":
        """Instantiate the component and run its ``mount()``.

        ``props`` are passed to ``mount()``, matching how the parent view
        passes props when it constructs a component.

        Returns self, so construction and mounting read as one expression.
        """
        component = self.component_class()
        component.mount(**props)
        self.component = component
        return self

    def _require_mounted(self) -> Any:
        if self.component is None:
            raise RuntimeError("Component not mounted. Call client.mount() first.")
        return self.component

    def send_event(self, event_name: str, **params: Any) -> Dict[str, Any]:
        """Call the component method named ``event_name``.

        Raises:
            RuntimeError: if not mounted.
            NoHandlerFoundError: if the component has no such method — a
                renamed handler should fail loudly rather than silently
                no-op, which is how a test can pass while the feature is
                broken.
            EventRejectedError: if the transports would refuse the event
                (a method without ``@event_handler``, a private name, a
                server-push or server-only method; #4101).
        """
        component = self._require_mounted()

        from .decorators import is_push_only
        from .security.event_guard import is_safe_event_name
        from .websocket_utils import _check_event_security

        if not is_safe_event_name(event_name):
            raise EventRejectedError("Blocked unsafe event name: %s" % event_name)
        handler = getattr(component, event_name, None)
        if handler is None or not callable(handler) or is_push_only(component, event_name, handler):
            raise NoHandlerFoundError(f"{type(component).__name__} has no handler {event_name!r}")
        # The check every transport runs on a component event, so a test
        # cannot pass for a method the browser cannot reach.
        security_error = _check_event_security(handler, component, event_name)
        if security_error:
            raise EventRejectedError(security_error)

        state_before = self.get_state()
        started = time.perf_counter()
        _run_step(component, "event", handler, **params)
        duration_ms = (time.perf_counter() - started) * 1000

        result = {
            "success": True,
            "error": None,
            "state_before": state_before,
            "state_after": self.get_state(),
            "duration_ms": duration_ms,
        }
        self.events.append({"event": event_name, "params": params, **result})
        return result

    def get_state(self) -> Dict[str, Any]:
        """Public (non-underscore) attributes on the component.

        Underscore-prefixed attributes are internal by the framework's own
        convention and are deliberately not exposed, so a test asserting on
        component state sees the same surface a template would.
        """
        component = self._require_mounted()
        return {k: v for k, v in vars(component).items() if not k.startswith("_")}

    def get_event_history(self) -> List[Dict[str, Any]]:
        """Every event sent through this client, with before/after state."""
        return list(self.events)

    def render(self) -> str:
        """Render the component to HTML."""
        return str(self._require_mounted().render())

    def assert_state(self, **expected: Any) -> None:
        """Assert the component's public state equals ``expected`` exactly."""
        actual = self.get_state()
        assert actual == expected, f"expected {expected!r}, got {actual!r}"

    def assert_state_contains(self, **expected: Any) -> None:
        """Assert the public state contains ``expected`` (subset match)."""
        actual = self.get_state()
        for key, value in expected.items():
            assert key in actual, f"{key!r} missing from component state"
            assert actual[key] == value, f"{key!r}: expected {value!r}, got {actual[key]!r}"


class SnapshotTestMixin:
    """
    Mixin for snapshot testing rendered output.

    Stores snapshots in a 'snapshots' directory relative to the test file.
    Set update_snapshots=True or use --update-snapshots pytest flag to
    update stored snapshots.

    Usage:
        class TestMyView(TestCase, SnapshotTestMixin):
            snapshot_dir = 'snapshots'  # Default

            def test_renders_correctly(self):
                html = render_view()
                self.assert_html_snapshot('my_view_default', html)
    """

    snapshot_dir: str = "snapshots"
    update_snapshots: bool = False

    def _get_snapshot_path(self, name: str) -> Path:
        """Get the path to a snapshot file."""
        # Get the test file's directory
        test_file = inspect.getfile(self.__class__)
        test_dir = Path(test_file).parent

        # Create snapshots directory if needed
        snapshot_path = test_dir / self.snapshot_dir
        snapshot_path.mkdir(parents=True, exist_ok=True)

        return snapshot_path / f"{name}.snapshot"

    def assert_snapshot(self, name: str, content: str) -> None:
        """
        Compare content against stored snapshot.

        Args:
            name: Unique name for this snapshot
            content: Content to compare/store

        Raises:
            AssertionError: If content doesn't match stored snapshot
        """
        snapshot_path = self._get_snapshot_path(name)

        # Check if we should update
        should_update = self.update_snapshots or os.environ.get("UPDATE_SNAPSHOTS", "").lower() in (
            "1",
            "true",
        )

        if should_update or not snapshot_path.exists():
            # Write new snapshot
            snapshot_path.write_text(content, encoding="utf-8")
            if not should_update:
                # First time creating - just pass
                return
        else:
            # Compare with existing
            expected = snapshot_path.read_text(encoding="utf-8")
            if content != expected:
                # Generate diff-like output
                raise AssertionError(
                    f"Snapshot '{name}' doesn't match.\n"
                    f"Expected ({len(expected)} chars):\n{expected[:500]}{'...' if len(expected) > 500 else ''}\n\n"
                    f"Got ({len(content)} chars):\n{content[:500]}{'...' if len(content) > 500 else ''}\n\n"
                    f"Run with UPDATE_SNAPSHOTS=1 to update."
                )

    def assert_html_snapshot(self, name: str, html: str) -> None:
        """
        Compare HTML with normalization (whitespace, etc.).

        Normalizes HTML before comparison:
        - Collapses multiple whitespace to single space
        - Removes leading/trailing whitespace per line
        - Removes HTML comments

        Args:
            name: Unique name for this snapshot
            html: HTML content to compare/store
        """
        normalized = self._normalize_html(html)
        self.assert_snapshot(f"{name}.html", normalized)

    def _normalize_html(self, html: str) -> str:
        """Normalize HTML for consistent comparison."""
        # Remove HTML comments
        html = re.sub(r"<!--.*?-->", "", html, flags=re.DOTALL)

        # Collapse whitespace
        html = re.sub(r"\s+", " ", html)

        # Clean up around tags
        html = re.sub(r">\s+<", ">\n<", html)

        # Strip lines
        lines = [line.strip() for line in html.split("\n")]
        return "\n".join(line for line in lines if line)


def performance_test(
    max_time_ms: float = 100,
    max_queries: int = 10,
    track_memory: bool = False,
    max_memory_bytes: Optional[int] = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Decorator for performance testing event handlers.

    Fails the test if execution time or query count exceeds thresholds.

    Args:
        max_time_ms: Maximum execution time in milliseconds
        max_queries: Maximum number of database queries
        track_memory: Whether to track memory usage (slower)
        max_memory_bytes: Maximum memory allocation in bytes (requires track_memory=True)

    Usage:
        @performance_test(max_time_ms=50, max_queries=5)
        def test_fast_search(self):
            client = LiveViewTestClient(SearchView)
            client.mount()
            result = client.send_event('search', query='test')
            assert result['success']

    Note:
        Query tracking requires Django's database connection to be configured.
        Memory tracking requires the `tracemalloc` module.
    """

    def decorator(test_func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(test_func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            from django.db import connection, reset_queries
            from django.conf import settings

            # Enable query logging temporarily
            old_debug = settings.DEBUG
            settings.DEBUG = True
            reset_queries()

            # Track memory if requested
            memory_before: Optional[int] = None
            if track_memory:
                import tracemalloc

                tracemalloc.start()
                memory_before = tracemalloc.get_traced_memory()[0]

            # Run the test
            start_time = time.perf_counter()
            try:
                result = test_func(*args, **kwargs)
            finally:
                elapsed_ms = (time.perf_counter() - start_time) * 1000
                query_count = len(connection.queries)

                # Track memory
                memory_used = None
                if track_memory:
                    import tracemalloc

                    memory_after = tracemalloc.get_traced_memory()[0]
                    memory_used = memory_after - (memory_before or 0)
                    tracemalloc.stop()

                # Restore settings
                settings.DEBUG = old_debug

            # Check thresholds
            errors = []

            if elapsed_ms > max_time_ms:
                errors.append(f"Execution time {elapsed_ms:.2f}ms exceeded max {max_time_ms}ms")

            if query_count > max_queries:
                # Include query details for debugging
                query_summary = []
                for q in connection.queries[:5]:
                    sql = q.get("sql", "")[:80]
                    query_summary.append(f"  - {sql}...")
                errors.append(
                    f"Query count {query_count} exceeded max {max_queries}.\n"
                    f"First {min(5, query_count)} queries:\n" + "\n".join(query_summary)
                )

            if max_memory_bytes is not None and memory_used is not None:
                if memory_used > max_memory_bytes:
                    errors.append(
                        f"Memory usage {memory_used:,} bytes exceeded max {max_memory_bytes:,} bytes"
                    )

            if errors:
                raise AssertionError("Performance test failed:\n" + "\n".join(errors))

            return result

        return wrapper

    return decorator


class MockRequest:
    """
    Simple mock request for testing LiveViews.

    Provides the minimum interface needed by most LiveViews:
    - user (AnonymousUser by default)
    - session (empty dict by default)
    - GET, POST dicts
    - path, method attributes
    """

    def __init__(
        self,
        user: Optional[Any] = None,
        session: Optional[Dict] = None,
        get_params: Optional[Dict] = None,
        post_params: Optional[Dict] = None,
        path: str = "/",
    ):
        from django.contrib.auth.models import AnonymousUser

        self.user = user or AnonymousUser()
        self.session = session or {}
        self.GET = get_params or {}
        self.POST = post_params or {}
        self.path = path
        self.method = "GET"


def create_test_view(view_class: Type, user: Optional[Any] = None, **mount_params: Any) -> Any:
    """
    Helper to quickly create and mount a view for testing.

    Args:
        view_class: The LiveView class
        user: Optional user for authenticated views
        **mount_params: Parameters to pass to mount()

    Returns:
        The mounted view instance

    Example:
        view = create_test_view(CounterView, count=5)
        assert view.count == 5
    """
    client = LiveViewTestClient(view_class, user=user)
    client.mount(**mount_params)
    return client.view_instance


def render_template_string(source: str, context: Optional[Dict[str, Any]] = None) -> str:
    """Render a template string through djust's Rust template engine.

    The engine a LiveView's template renders through, without a view: no
    ``dj-id`` attributes, no VDOM. Component tags (``{% call %}``,
    ``{% slot %}``) and the ``djust_components`` tags are available. For a
    test that a template fragment renders the same as under Django's engine,
    or that a filter behaves as expected::

        from djust.testing import render_template_string

        assert render_template_string("{{ n|floatformat:2 }}", {"n": 1.5}) == "1.50"

    Args:
        source: The template source.
        context: The variables the template reads.

    Returns:
        The rendered string.
    """
    from djust._rust import render_template

    _ensure_component_tags_registered()
    return render_template(source, dict(context or {}))


def render_component(name: str, content: str = "", **assigns: Any) -> str:
    """Render a registered function component through the Rust engine.

    Renders ``{% call "<name>" key=value ... %}<content>{% endcall %}`` —
    what a LiveView template that calls the component renders — and returns
    its output. The assigns are validated as the template tag validates them,
    so a missing required assign fails here as it would on the page::

        from djust.testing import render_component

        html = render_component("status_badge", status="done")
        assert 'class="badge badge-done"' in html

    Args:
        name: The name the component was registered under
            (``@component(name=...)`` or ``register_component``).
        content: The body between ``{% call %}`` and ``{% endcall %}``
            (template source; ``{% slot %}`` blocks are allowed).
        **assigns: The component's assigns.

    Returns:
        The rendered HTML.

    Raises:
        LookupError: if no component is registered under ``name``.
    """
    from djust.components.function_component import get_component

    if get_component(name) is None:
        raise LookupError(f"No component is registered under {name!r}.")
    for key in assigns:
        if not key.isidentifier():
            raise ValueError(f"Assign name {key!r} is not a valid identifier.")
    args = "".join(f" {key}={key}" for key in assigns)
    # The name is passed through the context, never interpolated into the source.
    source = "{% call __djust_component_name" + args + " %}" + content + "{% endcall %}"
    return render_template_string(source, {"__djust_component_name": name, **assigns})


@functools.cache
def _ensure_component_tags_registered() -> None:
    """Register the component tags with the Rust engine once per process.

    ``djust.components``' app config does this at startup; a test settings
    module that does not install that app still gets the tags here.
    """
    # functools.cache makes the body run once per process: no module-level flag.
    from djust.components.rust_handlers import register_with_rust_engine

    register_with_rust_engine()


def assert_all_routed_liveviews_allowlisted() -> None:
    """Assert EVERY URL-routed LiveView's module is permitted by the allowlist.

    A single unit-test guard for the #1674 gap: a routed LiveView forgotten
    from ``LIVEVIEW_ALLOWED_MODULES`` is invisible to per-view tests (which
    instantiate the class directly, bypassing the mount allowlist) and nearly
    invisible at runtime (it silently degrades to HTTP fallback). Drop this in
    one test and the whole app is covered.

    Walks the root URLconf via the same discovery the ``djust.V005`` system
    check uses (single source of truth), and asks the WebSocket mount gate
    itself (``djust.security.mount.is_view_path_allowed``, a dotted-segment
    match: ``"myapp"`` does not admit ``myapp_docs``, #3994). No-op when the
    allowlist is unset/empty (allow-all).

    Raises:
        AssertionError: listing every routed view the WebSocket mount would
            refuse.
    """
    from django.conf import settings

    from djust.checks.components import _routed_liveview_classes
    from djust.security.mount import is_view_path_allowed

    allowed = getattr(settings, "LIVEVIEW_ALLOWED_MODULES", None)
    if not allowed:
        return
    missing = []
    for view_class in _routed_liveview_classes():
        module = getattr(view_class, "__module__", "") or ""
        view_path = f"{module}.{getattr(view_class, '__name__', '')}"
        if not is_view_path_allowed(view_path):
            missing.append(view_path)
    if missing:
        raise AssertionError(
            "URL-routed LiveViews not permitted by LIVEVIEW_ALLOWED_MODULES "
            f"{list(allowed)} — their WebSocket mounts would be rejected and "
            f"events would silently fall back to HTTP: {sorted(set(missing))}. "
            "Add the missing module(s) to LIVEVIEW_ALLOWED_MODULES (#1674)."
        )


# ============================================================================
# Fuzz payloads
# ============================================================================

# XSS payloads — if any of these appear unescaped in rendered HTML,
# the auto-escaping is broken.
XSS_PAYLOADS = [
    '<script>alert("xss")</script>',
    "<img src=x onerror=alert(1)>",
    '"><svg onload=alert(1)>',
    "'; DROP TABLE users; --",
    "${7*7}",
    "{{constructor.constructor('return this')()}}",
    '<a href="javascript:alert(1)">click</a>',
]

# Type-confusion payloads — wrong types for common parameter signatures
TYPE_PAYLOADS: Dict[str, List[Any]] = {
    "str": [None, 0, True, [], {}, "", "x" * 10000],
    "int": [None, "not_a_number", "", True, -1, 0, 2**31, 3.14],
    "float": [None, "nan", "", True, float("inf")],
    "bool": [None, "yes", 0, 1, "", "false"],
}

# Unique fragments from XSS_PAYLOADS that should never appear in safe HTML.
# These check for UNESCAPED tags/attributes — if the `<` is escaped to `&lt;`,
# the browser treats it as text (safe), even if `onerror=` appears in the text.
_XSS_SENTINELS = [
    '<script>alert("xss")',  # unescaped script tag with payload
    "<img src=x onerror=",  # unescaped img tag with event handler
    "<svg onload=",  # unescaped svg tag with event handler
    '<a href="javascript:',  # unescaped anchor with javascript: URL
    "DROP TABLE users",  # SQL injection (no HTML escaping relevant)
]


def _discover_views(app_label: Optional[str] = None) -> Iterator[Type[Any]]:
    """Discover all LiveView subclasses, optionally filtered by app label.

    Auto-imports views modules from installed Django apps so that
    __subclasses__() can find them.
    """
    import importlib

    from django.apps import apps
    from djust.live_view import LiveView

    # Auto-import views modules from installed apps so subclasses are registered
    for app_config in apps.get_app_configs():
        if app_label and app_config.label != app_label:
            continue
        for suffix in ("views", "admin_views", "djust_admin"):
            module_name = f"{app_config.name}.{suffix}"
            try:
                importlib.import_module(module_name)
            except ImportError:
                pass  # Optional module — app may not have views/admin_views

    def _walk(cls: Type[Any]) -> Iterator[Type[Any]]:
        for sub in cls.__subclasses__():
            yield sub
            yield from _walk(sub)

    for cls in _walk(LiveView):
        module = getattr(cls, "__module__", "") or ""
        # Skip internal framework classes
        if module.startswith("djust.") and "test" not in module and "example" not in module:
            continue
        if app_label:
            parts = module.split(".")
            if parts[0] != app_label:
                continue
        # Skip abstract bases without a template
        if not getattr(cls, "template_name", None) and not getattr(cls, "template", None):
            continue
        yield cls


def _get_handlers(cls: Type[Any]) -> Dict[str, Any]:
    """The event handlers of a view class, with their public parameter metadata.

    Exactly the handlers dispatch resolves (``_parameter_metadata``'s shared
    discovery, ADR-037): an undecorated method is not included, because the
    server refuses to call it. A strict handler's parameters come from its
    compiled contract, a legacy handler's from its decorator. Server functions
    are not event handlers and are not included.
    """
    from djust._internal.transport.parameter_metadata import (
        declaration_method,
        declared_handlers,
        handler_metadata,
    )

    handlers = {}
    for handler in declared_handlers(cls):
        method = declaration_method(handler.member, handler.function, cls)
        metadata = handler_metadata(method).get("event_handler", {})
        params = [p for p in metadata.get("params", []) if p.get("kind") not in _VARIADIC_KINDS]
        handlers[handler.name] = {**metadata, "params": params}
    return handlers


_VARIADIC_KINDS = ("var_keyword", "var_positional")


def _make_fuzz_params(handler_meta: Dict[str, Any]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Generate fuzz parameter dicts for a handler based on its signature.

    Yields (description, params_dict) tuples.
    """
    params = handler_meta.get("params", [])
    accepts_kwargs = handler_meta.get("accepts_kwargs", False)

    # 1. XSS payloads — inject into every string parameter
    for payload in XSS_PAYLOADS:
        fuzz_params: Dict[str, Any] = {}
        for p in params:
            ptype = p.get("type", "str")
            if ptype in ("str", None):
                fuzz_params[p["name"]] = payload
            elif ptype == "int":
                fuzz_params[p["name"]] = 0
            elif ptype == "float":
                fuzz_params[p["name"]] = 0.0
            elif ptype == "bool":
                fuzz_params[p["name"]] = False
            else:
                fuzz_params[p["name"]] = payload
        if accepts_kwargs:
            fuzz_params["_fuzz_extra"] = payload
        if fuzz_params:
            yield f"xss: {payload[:30]}", fuzz_params

    # 2. Type confusion — send wrong types for each parameter
    for p in params:
        ptype = p.get("type", "str")
        payloads = TYPE_PAYLOADS.get(ptype, TYPE_PAYLOADS["str"])
        for bad_value in payloads:
            fuzz_params = {}
            for p2 in params:
                if p2["name"] == p["name"]:
                    fuzz_params[p2["name"]] = bad_value
                elif not p2.get("required", True):
                    continue  # skip optional params
                else:
                    # Provide a valid default for other required params
                    pt = p2.get("type", "str")
                    if pt == "int":
                        fuzz_params[p2["name"]] = 0
                    elif pt == "float":
                        fuzz_params[p2["name"]] = 0.0
                    elif pt == "bool":
                        fuzz_params[p2["name"]] = False
                    else:
                        fuzz_params[p2["name"]] = ""
            yield f"type({p['name']}={bad_value!r:.20})", fuzz_params

    # 3. Empty call — no params at all
    yield "empty_params", {}

    # 4. Missing required params — one at a time
    required = [p for p in params if p.get("required", True)]
    for skip_param in required:
        fuzz_params = {}
        for p in params:
            if p["name"] == skip_param["name"]:
                continue
            if not p.get("required", True):
                continue
            pt = p.get("type", "str")
            if pt == "int":
                fuzz_params[p["name"]] = 0
            elif pt == "float":
                fuzz_params[p["name"]] = 0.0
            elif pt == "bool":
                fuzz_params[p["name"]] = False
            else:
                fuzz_params[p["name"]] = ""
        yield f"missing({skip_param['name']})", fuzz_params


def _check_xss_in_html(html: str) -> List[str]:
    """Check if rendered HTML contains unescaped XSS sentinels.

    Returns list of found sentinels (empty = safe).
    """
    html_lower = html.lower()
    return [s for s in _XSS_SENTINELS if s in html_lower]


class LiveViewSmokeTest:
    """
    Mixin for automated smoke testing and fuzz testing of LiveViews.

    Auto-discovers all LiveView subclasses in your project (or a specific app),
    mounts each one, renders with the Rust engine, and optionally fuzzes every
    event handler with XSS payloads and type-confusion values.

    Usage:
        from django.test import TestCase
        from djust.testing import LiveViewSmokeTest

        class TestAllCRMViews(TestCase, LiveViewSmokeTest):
            app_label = "crm"       # only test views in this app
            max_queries = 20        # fail if render exceeds this many queries
            fuzz = True             # fuzz event handlers (default: True)

            # Optional: skip views that need special setup
            skip_views = []

            # Optional: provide mount params, user or a query budget per view
            view_config = {
                # DealDetailView: {"mount_params": {"object_id": 1}, "user": staff_user,
                #                  "max_queries": 8},
                # A view whose object comes from its route (ModelFormMixin) needs the
                # route's kwargs, or the object check denies it at mount:
                # EditDealView: {"route_kwargs": {"pk": 1}, "user": staff_user},
            }

    A view can also declare its own budget next to the code that spends it
    (``query_budget = 3`` on the view, or ``{"mount": 2, "render": 1,
    "events": {"search": 2}}``); see :attr:`djust.LiveView.query_budget`. The
    same declaration is measured at run time in ``DEBUG`` (``djust._internal.transport.query_budget``).

    What it tests:
        - test_smoke_render: Each view mounts and renders without exceptions
        - test_smoke_queries: Each view stays within its query budget:
          ``view_config[View]["max_queries"]``, else ``View.query_budget``,
          else the class-wide ``max_queries``
        - test_smoke_event_queries: Each handler with an event budget
          (``query_budget["event"]`` / ``["events"]``) stays within it, over
          ``view_config[View]["event_params"]`` and the fuzz payloads
        - test_fuzz_xss: XSS payloads don't appear unescaped in output
        - test_fuzz_no_unhandled_crash: Fuzz payloads don't escape send_event()
        - test_fuzz_handlers_succeed: Handlers handle all fuzz input gracefully (no exceptions)

    Fuzzing covers the ``@event_handler`` handlers, which are everything a
    client event can call (#4101).
    """

    # Override in subclass
    app_label: Optional[str] = None
    max_queries: int = 50
    fuzz: bool = True
    skip_views: List[Type] = []
    view_config: Dict[Type, Dict[str, Any]] = {}

    def _get_views(self) -> List[Type]:
        """Get views to test."""
        views = list(_discover_views(self.app_label))
        skip_set = set(self.skip_views)
        return [v for v in views if v not in skip_set]

    def _make_client(self, view_class: Type[Any]) -> LiveViewTestClient:
        """Create and mount a test client for a view.

        The smoke and fuzz tests send one event per payload, each on a fresh
        client: many events from one caller. They check how a handler takes its
        input, not its ``@rate_limit``, which the client applies through the
        shared per-caller store (#4085), so each fresh client starts with a full
        budget.
        """
        from .rate_limit import reset_handler_buckets

        reset_handler_buckets()
        config = self.view_config.get(view_class, {})
        user = config.get("user")
        mount_params = config.get("mount_params", {})

        client = LiveViewTestClient(view_class, user=user)
        # A view whose object comes from its route (ModelFormMixin) needs the route's
        # kwargs, and the post-mount object check denies it otherwise (#3977).
        if config.get("route_kwargs") is not None:
            client.mount(route_kwargs=config["route_kwargs"], **mount_params)
        else:
            client.mount(**mount_params)
        return client

    def test_smoke_render(self) -> None:
        """Every discovered view mounts and renders without exceptions."""
        errors = []
        views = self._get_views()

        for view_class in views:
            name = f"{view_class.__module__}.{view_class.__name__}"
            try:
                client = self._make_client(view_class)
                html = client.render()
                if not html or len(html) < 10:
                    errors.append(f"{name}: render returned empty/tiny HTML ({len(html)} chars)")
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")

        if errors:
            raise AssertionError(
                f"Smoke render failed for {len(errors)}/{len(views)} views:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def _resolve_query_budget(self, view_class: Type[Any]) -> Dict[str, Tuple[int, str]]:
        """Return the query budget for *view_class* as ``{phase: (limit, source)}``.

        Most local wins: ``view_config[View]["max_queries"]``, then the
        view's own ``query_budget``, then the class-wide ``max_queries``.
        The phase is ``"total"`` (mount + first render, an int budget) or
        ``"mount"`` / ``"render"`` (a dict budget, each phase measured on
        its own; a phase the dict leaves out falls back to ``max_queries``).
        A budget the smoke test cannot enforce raises ``ValueError``: an
        unenforced budget would read as protection and give none. The
        ``"event"`` / ``"events"`` keys are enforced by
        :meth:`test_smoke_event_queries`, and validated here as well, so a
        misspelt handler name fails whichever smoke test runs first.
        """
        from djust._internal.transport.query_budget import declared_budget, is_declared, valid_count

        config = self.view_config.get(view_class, {})
        if "max_queries" in config:
            return {"total": (valid_count(config["max_queries"], "max_queries"), "view_config")}
        parsed = declared_budget(view_class)  # also rejects a misspelt or unmeasurable handler
        if not is_declared(view_class):
            return {"total": (valid_count(self.max_queries, "max_queries"), "")}
        if parsed.total is not None:
            return {"total": (parsed.total, "query_budget")}
        resolved: Dict[str, Tuple[int, str]] = {}
        for phase in ("mount", "render"):
            declared = getattr(parsed, phase)
            if declared is not None:
                resolved[phase] = (declared, f"query_budget[{phase!r}]")
            else:
                resolved[phase] = (valid_count(self.max_queries, "max_queries"), "max_queries")
        return resolved

    def _resolve_event_budget(self, view_class: Type[Any]) -> Dict[str, Tuple[int, str]]:
        """Return the event budget of *view_class* as ``{handler: (limit, source)}``.

        ``query_budget["events"][name]`` wins over ``query_budget["event"]``,
        which covers every ``@event_handler`` of the view that a budget can be
        enforced on. A handler named in ``events`` that the view does not have, or
        that is ``async def`` or ``@background`` (nothing measures it), raises
        ``ValueError`` through ``declared_budget``, the reader the run-time meter,
        ``manage.py check`` and ``djust_audit`` share: a budget for a handler that
        cannot be measured would pass for protection. One covered only by the
        broad ``event`` number is left out here and reported by
        :meth:`test_smoke_event_queries` as not measured.
        """
        from djust._internal.transport.query_budget import (
            declared_budget,
            event_handlers,
            handler_problem,
        )

        parsed = declared_budget(view_class)
        if parsed.event is None and not parsed.events:
            return {}
        resolved: Dict[str, Tuple[int, str]] = {}
        for name, function in event_handlers(view_class).items():
            if name in parsed.events:
                resolved[name] = (parsed.events[name], f"query_budget['events'][{name!r}]")
            elif parsed.event is not None and handler_problem(function) is None:
                resolved[name] = (parsed.event, "query_budget['event']")
        return resolved

    def test_smoke_queries(self) -> None:
        """Every discovered view mounts and renders within its query budget."""
        from django.conf import settings
        from django.db import connection, reset_queries

        errors = []
        views = self._get_views()

        for view_class in views:
            name = f"{view_class.__module__}.{view_class.__name__}"
            old_debug = settings.DEBUG
            try:
                budget = self._resolve_query_budget(view_class)
                settings.DEBUG = True
                reset_queries()

                client = self._make_client(view_class)
                mount_count = len(connection.queries)
                reset_queries()
                client.render()
                render_count = len(connection.queries)

                if "total" in budget:
                    limit, source = budget["total"]
                    total = mount_count + render_count
                    if total > limit:
                        origin = f", from {source}" if source else ""
                        errors.append(f"{name}: {total} queries (max {limit}{origin})")
                else:
                    for phase, count in (("mount", mount_count), ("render", render_count)):
                        limit, source = budget[phase]
                        if count > limit:
                            errors.append(
                                f"{name}: {phase} ran {count} queries (max {limit}, from {source})"
                            )
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")
            finally:
                settings.DEBUG = old_debug

        if errors:
            raise AssertionError(
                f"Query threshold exceeded for {len(errors)}/{len(views)} views:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def _event_payloads(
        self, view_class: Type[Any], handler_name: str, handler_meta: Dict[str, Any]
    ) -> Iterator[Tuple[str, Dict[str, Any]]]:
        """The parameter sets an event budget is measured over.

        ``view_config[View]["event_params"][handler]`` (a dict, or a list of
        dicts) first: a handler that needs a real object id fails every
        generated payload before it queries, and only parameters the test
        author supplies reach its query. Then the payloads the fuzz tests use.
        """
        given = self.view_config.get(view_class, {}).get("event_params", {}).get(handler_name)
        if given is not None:
            sets = [given] if isinstance(given, dict) else given
            if not isinstance(sets, list) or not all(isinstance(item, dict) for item in sets):
                raise ValueError(
                    f"view_config event_params for {handler_name!r} must be a dict or a "
                    f"list of dicts, got {given!r}"
                )
            for index, params in enumerate(sets):
                yield f"event_params[{index}]", params
        yield from _make_fuzz_params(handler_meta)

    def test_smoke_event_queries(self) -> None:
        """Every handler with an event budget stays within it.

        Runs whether or not ``fuzz`` is on: a budget the suite accepted but
        skipped would read as protection and give none. Each budgeted handler
        is called with the supplied ``event_params`` and the generated fuzz
        payloads, each on a freshly mounted view; the most queries any call
        ran is compared with the budget. A handler none of whose calls
        succeeded was not measured (it failed before doing its work): that is
        an error when the view named the handler in ``events``, and a
        ``UserWarning`` when only the broad ``event`` number covers it.
        """
        import warnings

        from djust._internal.transport.query_budget import declared_budget, unmeasurable_handlers

        errors = []
        views = self._get_views()

        for view_class in views:
            name = f"{view_class.__module__}.{view_class.__name__}"
            try:
                budget = self._resolve_event_budget(view_class)
                skipped = unmeasurable_handlers(view_class, declared_budget(view_class))
                if skipped:
                    warnings.warn(
                        f"{name}: query_budget['event'] was not measured for "
                        f"{', '.join(n for n, _ in skipped)}: "
                        + "; ".join(f"{n} is {why}" for n, why in skipped),
                        UserWarning,
                        stacklevel=2,
                    )
                if not budget:
                    continue
                handlers = _get_handlers(view_class)
                unmeasured = []
                for handler_name, (limit, source) in budget.items():
                    worst, worst_desc, succeeded, last_error = 0, "", False, ""
                    for desc, params in self._event_payloads(
                        view_class, handler_name, handlers[handler_name]
                    ):
                        try:
                            client = self._make_client(view_class)
                            # The handler's own queries, as the run-time meter counts
                            # them: not the per-event object-permission re-check.
                            client._measure_event_queries = True
                            result = client.send_event(handler_name, **params)
                        except Exception as exc:  # a payload the handler cannot take
                            last_error = f"{type(exc).__name__}: {exc}"
                            continue
                        if result["success"]:
                            succeeded = True
                        else:
                            last_error = str(result.get("error") or "")
                        spent = client.last_event_queries or 0
                        if spent > worst:
                            worst, worst_desc = spent, desc
                    if worst > limit:
                        errors.append(
                            f"{name}.{handler_name}: ran {worst} queries "
                            f"(max {limit}, from {source}) [{worst_desc}]"
                        )
                    elif not succeeded:
                        # A handler the view NAMED in ``events`` must be measured:
                        # that budget would otherwise pass for protection. One
                        # covered only by the broad ``event`` number is measured
                        # where it can be and reported where it cannot.
                        if source.startswith("query_budget['events']"):
                            errors.append(
                                f"{name}.{handler_name}: no call succeeded, so its event budget "
                                f"was not measured ({last_error or 'no payload to send'}). Give "
                                f"view_config[{view_class.__name__}]['event_params']"
                                f"[{handler_name!r}] parameters the handler accepts."
                            )
                        else:
                            unmeasured.append(handler_name)
                if unmeasured:
                    warnings.warn(
                        f"{name}: query_budget['event'] was not measured for "
                        f"{', '.join(sorted(unmeasured))}: no generated call to them succeeded. "
                        "Give view_config[View]['event_params'][handler] parameters they accept.",
                        UserWarning,
                        stacklevel=2,
                    )
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")

        if errors:
            raise AssertionError(
                f"Event query budget exceeded for {len(errors)}/{len(views)} views:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def test_fuzz_xss(self) -> None:
        """XSS payloads in handler params don't appear unescaped in rendered output."""
        if not self.fuzz:
            return

        errors = []
        views = self._get_views()

        for view_class in views:
            view_name = f"{view_class.__module__}.{view_class.__name__}"
            handlers = _get_handlers(view_class)
            if not handlers:
                continue

            for handler_name, handler_meta in handlers.items():
                for desc, fuzz_params in _make_fuzz_params(handler_meta):
                    if not desc.startswith("xss:"):
                        continue

                    try:
                        client = self._make_client(view_class)
                        client.send_event(handler_name, **fuzz_params)
                        html = client.render()

                        found = _check_xss_in_html(html)
                        if found:
                            errors.append(
                                f"{view_name}.{handler_name} [{desc}]: "
                                f"unescaped XSS sentinel(s): {found}"
                            )
                    except Exception:
                        # Handler crashing on fuzz input is acceptable —
                        # it's an unhandled crash test, not XSS test
                        pass

        if errors:
            raise AssertionError(
                f"XSS escaping failures ({len(errors)}):\n" + "\n".join(f"  - {e}" for e in errors)
            )

    def test_fuzz_no_unhandled_crash(self) -> None:
        """Fuzz payloads don't cause unhandled exceptions that escape send_event().

        This test catches exceptions that completely bypass the handler execution
        (e.g., errors in mount() or render() itself).
        """
        if not self.fuzz:
            return

        crashes = []
        views = self._get_views()

        for view_class in views:
            view_name = f"{view_class.__module__}.{view_class.__name__}"
            handlers = _get_handlers(view_class)
            if not handlers:
                continue

            for handler_name, handler_meta in handlers.items():
                for desc, fuzz_params in _make_fuzz_params(handler_meta):
                    try:
                        client = self._make_client(view_class)
                        client.send_event(handler_name, **fuzz_params)
                        # send_event catches exceptions and returns success=False,
                        # which is fine. We only care about exceptions that
                        # escape the handler boundary.
                    except Exception as e:
                        crashes.append(
                            f"{view_name}.{handler_name} [{desc}]: {type(e).__name__}: {e}"
                        )

        if crashes:
            raise AssertionError(
                f"Unhandled crashes from fuzz input ({len(crashes)}):\n"
                + "\n".join(f"  - {e}" for e in crashes)
            )

    def test_fuzz_handlers_succeed(self) -> None:
        """Fuzz payloads should be handled gracefully by handlers (no success=False).

        Unlike test_fuzz_no_unhandled_crash which only catches exceptions that escape
        send_event(), this test checks that handlers properly handle fuzz input without
        raising exceptions. Handlers that fail return {"success": False}, indicating
        a bug in validation or error handling.
        """
        if not self.fuzz:
            return

        failures = []
        views = self._get_views()

        for view_class in views:
            view_name = f"{view_class.__module__}.{view_class.__name__}"
            handlers = _get_handlers(view_class)
            if not handlers:
                continue

            for handler_name, handler_meta in handlers.items():
                for desc, fuzz_params in _make_fuzz_params(handler_meta):
                    try:
                        client = self._make_client(view_class)
                        result = client.send_event(handler_name, **fuzz_params)

                        # Check if handler raised an exception (success=False with
                        # error). A refusal of the payload by parameter validation
                        # (``validation_details``) is the transports' standard
                        # invalid-parameter answer, given before the handler runs:
                        # the input was handled, not a handler failure (#4093).
                        if (
                            not result["success"]
                            and result.get("error")
                            and "validation_details" not in result
                        ):
                            failures.append(
                                f"{view_name}.{handler_name} [{desc}]: {result['error']}"
                            )
                    except Exception:
                        # Exceptions that escape mount/send_event are caught by
                        # test_fuzz_no_unhandled_crash — we only care about handler
                        # errors here (success=False).
                        pass

        if failures:
            raise AssertionError(
                f"Handler exceptions from fuzz input ({len(failures)}):\n"
                + "\n".join(f"  - {e}" for e in failures)
            )


# These helpers allocate no pool or registry resources unless a test opts in.
from ._clock_testing import (  # noqa: E402, F401
    ManualClock,
    DeterministicClockExecutor,
    clocks_disabled,
)
