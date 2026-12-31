"""Fresh request authorization for the staged explicit runtime policy.

Transport adapters supply trusted requests, never client event parameters.
Django's get_user verifies the session backend and authentication hash:
https://docs.djangoproject.com/en/5.2/ref/contrib/auth/#django.contrib.auth.get_user
"""

from copy import copy
from typing import Any

from djust._internal.exposure.core import ExposureError
from djust._internal.exposure.sessions import StateBinding, request_binding, session_store_supported
from djust._internal.state.session_merge import track_session


def establish_mount_session(
    request: Any, replacement: str | None = None, *, ephemeral: bool = True
) -> str | None:
    """Mount fresh when the presented session no longer exists (#3201).

    The browser can present a session cookie whose session the store has lost:
    a cache flush or restart, eviction, expiry or ``clearsessions``. The first
    storage read clears such a key, and the mount's state binding then has no
    session to bind to. Here the mount gets a replacement server session and
    runs as anonymous, since a lost session cannot vouch for the user the
    socket authenticated as at connect time.

    Scope, deliberately narrow:

    - Only a key that was PRESENT and is now missing is replaced. A request
      with no session key at all is left exactly as before (the binding
      refuses it), so a cookieless socket cannot mint sessions. A socket
      presenting a key the store does not have (any value Django accepts as
      a key, 8+ characters) gets one replacement session row, as an HTTP GET
      with that cookie gets a new session; the key may come from the cookie
      even when the connect-time read already cleared it (#4102).
    - A session the store still has keeps its identity, whoever it belongs
      to. The replacement key is server-generated, so a client cannot fix it.
    - ``replacement`` is the key this connection already created for the same
      vanished key. It is reused while it still exists, so repeated mount
      frames on one socket do not create one row each.
    - ``ephemeral`` (the WebSocket mount, whose request is synthesized): the
      replacement is never sent to the browser, since no response carries a
      cookie. It is only useful for the life of the socket, so it expires
      after ``DJUST_SERVER_STATE_MAX_AGE`` (capped by ``SESSION_COOKIE_AGE``).
    - Not ephemeral (the SSE mount, which runs on the real stream request):
      the replacement is modified in place, so ``SessionMiddleware`` issues it
      as a cookie on the stream response, exactly as the HTTP GET issues a new
      session. SSE events are separate POSTs that need that cookie. It keeps
      Django's default lifetime, so a later login (whose ``cycle_key`` carries
      the expiry across) does not inherit a short one.

    With cache sessions, Django's ``load()`` also treats a failed cache READ
    as a missing session, so a transient backend read error takes this path
    too. The user's real session survives; this socket mounts anonymous.

    Returns the replacement key when one is in use, otherwise ``None``.
    """
    from django.conf import settings
    from django.contrib.auth import get_user

    from djust._internal.exposure.sessions import server_state_max_age

    session = getattr(request, "session", None)
    if not session_store_supported(type(session)):
        return None
    if not session.session_key:
        return None
    # Force the storage read. A missing/expired session clears its key here.
    session.get("_auth_user_id")
    if session.session_key:
        return None
    if replacement:
        reused = type(session)(replacement)
        reused.get("_auth_user_id")
        if reused.session_key == replacement:
            request.session = reused
            request.user = get_user(request)
            return replacement
    session.create()
    if ephemeral:
        session.set_expiry(min(server_state_max_age(), settings.SESSION_COOKIE_AGE))
        session.save()
    request.user = get_user(request)
    key: str | None = session.session_key
    return key


#: Where a socket keeps the request its last session read built (#4399):
#: ``(mounted request, monotonic time of the read, request)``.
_RECHECKED = "_djust_session_rechecked"


def session_recheck_interval() -> float:
    """``DJUST_CONFIG["session_recheck_interval"]`` in seconds; 0 when unset or invalid."""
    from djust.config import config

    value = config.get("session_recheck_interval", 0)
    if type(value) not in (int, float) or not value > 0:
        return 0.0
    return float(value)


def forget_session_recheck(view: Any) -> None:
    """Drop the request a socket reuses for its events (#4399): the next event reads the store."""
    view.__dict__.pop(_RECHECKED, None)


def fresh_socket_request(view: Any) -> Any:
    """Reload server session/auth instead of reusing socket-scope caches.

    Read from the store at most once per ``session_recheck_interval`` seconds
    per socket (#4399): within it an event reuses the request the last read
    built, session object and user included. So a session deleted, flushed or
    expired elsewhere stops this socket within that window. With the interval
    at 0 every event reads the store.
    """
    import time

    mounted = view._djust_mount_request
    session = mounted.session
    if not session_store_supported(type(session)) or not session.session_key:
        raise ExposureError("Explicit events require a supported live server session")
    interval = session_recheck_interval()
    if interval:
        kept = view.__dict__.get(_RECHECKED)
        if (
            kept is not None
            and kept[0] is mounted
            and kept[2].session.session_key == session.session_key
            and 0 <= time.monotonic() - kept[1] < interval
        ):
            return kept[2]
    read_at = time.monotonic()
    request = reload_request_session(mounted)
    if interval:
        # Its later saves check the stored row: one deleted or given to
        # another user meanwhile refuses the save (``SessionRevoked``) instead
        # of writing the session back (``_session_merge``).
        request.session._djust_recheck_window = True
        view.__dict__[_RECHECKED] = (mounted, read_at, request)
    else:
        view.__dict__.pop(_RECHECKED, None)
    return request


def reload_request_session(mounted: Any) -> Any:
    """A copy of ``mounted`` whose session and user are read from storage now.

    The session store must hold server state (``session_store_supported``) and
    the session must have a key; callers check that first. A session that was
    deleted, flushed or expired since ``mounted`` read it raises: the store
    clears the key, and a missing session may not silently become a new
    anonymous identity. Shared by the socket's server-originated turns
    (:func:`fresh_socket_request`) and the lazy fill of an explicit
    ``{% live_render %}`` child (#4154).
    """
    from django.contrib.auth import get_user

    session = mounted.session
    request = copy(mounted)
    request.session = type(session)(session.session_key)
    # Force a storage read even for anonymous users. Missing/expired sessions
    # clear the key and may not silently become a new anonymous identity.
    request.session.get("_auth_user_id")
    if request.session.session_key != session.session_key:
        raise ExposureError("Explicit event session is no longer valid")
    request.user = get_user(request)
    return request


def authorize_event(view: Any, request: Any, binding: StateBinding) -> Any:
    """Authorize a fresh request against immutable mounted identity.

    The SSE endpoint path is not the view route. Copy routing metadata (path,
    resolver match, slot and query string) from the trusted mount, while
    retaining the current request's principal/session/host.
    TenantMixin resolvers run again instead of using their mount-time cache.
    Exceptions deliberately propagate to the runtime's static denial envelope.
    """
    from djust.auth.core import check_view_auth

    request = _event_request(view, request, binding)
    # Django AccessMixin hooks consult self.request, not only their argument.
    previous = view.request
    view.request = request
    try:
        if check_view_auth(view, request, event=True) is not None:
            raise ExposureError("Explicit event authorization denied")
    except Exception:
        view.request = previous
        raise
    return request


async def aauthorize_event(view: Any, request: Any, binding: StateBinding) -> Any:
    """:func:`authorize_event` for async callers.

    With a sync ``check_permissions`` (or none) this is one
    ``sync_to_async(authorize_event)`` call, exactly as before. With
    ``async def check_permissions`` the request is prepared in a worker thread
    (session and user reads) and the view check is awaited on the event loop
    (:func:`~djust.auth.core.acheck_view_auth`).
    """
    from asgiref.sync import sync_to_async

    from djust.auth.core import acheck_view_auth, has_async_check_permissions

    if not has_async_check_permissions(view):
        return await sync_to_async(authorize_event)(view, request, binding)
    request = await sync_to_async(_event_request)(view, request, binding)
    previous = view.request
    view.request = request
    try:
        if await acheck_view_auth(view, request, event=True) is not None:
            raise ExposureError("Explicit event authorization denied")
    except Exception:
        view.request = previous
        raise
    return request


def apply_mount_route(request: Any, mounted: Any) -> None:
    """Give an already-copied live ``request`` the route of the ``mounted`` request.

    The principal (user, session, cookies, headers) stays the live request's;
    the route -- path, resolver match, slot target and page query -- comes
    from the request the view was mounted and authorized under. An SSE event
    arrives as a POST to /djust/sse/<id>/message/, whose own path and query
    never count (#4231, #4255). The caller must pass a copy: ``copy`` is
    shallow, so ``GET`` is copied and ``META`` re-assigned rather than
    mutating the live request's (or the mount's) objects.
    """
    request.path = mounted.path
    request.path_info = mounted.path_info
    # A view beside the page view (#3252) is bound to its own slot.
    request._djust_slot_target = getattr(mounted, "_djust_slot_target", None)
    request.resolver_match = mounted.resolver_match
    # The page query is routing metadata too (#4231).
    request.GET = mounted.GET.copy()
    request.META = {**request.META, "QUERY_STRING": mounted.META.get("QUERY_STRING", "")}


def _event_request(view: Any, request: Any, binding: StateBinding) -> Any:
    """The fresh, identity-checked request :func:`authorize_event` authorizes."""
    if request is None or binding is None:
        raise ExposureError("Explicit events require a fresh trusted request")
    request = copy(request)
    session = getattr(request, "session", None)
    if not session_store_supported(type(session)):
        raise ExposureError("Explicit events require a supported server session")
    session.get("_auth_user_id")
    # The turn's saves merge what this session object changes into the stored
    # session, so a write another request made meanwhile survives (#3347).
    track_session(session)
    apply_mount_route(request, view._djust_mount_request)
    resolver = getattr(view, "resolve_tenant", None)
    if callable(resolver):
        request.tenant = resolver(request)
    if request_binding(request) != binding:
        raise ExposureError("Explicit event identity changed; remount required")
    return request
