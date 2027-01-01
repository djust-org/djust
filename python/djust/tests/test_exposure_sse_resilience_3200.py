"""#3200/#3201 review round 2: the SSE transport, through the real SSE views.

Two SSE-only behaviours the WebSocket tests cannot reach:

- A background turn (``start_async``) outlives the event POST that queued it.
  In production that POST runs behind an ``async_to_sync`` bridge, so the task
  inherited the POST's asgiref executors, which die when the POST returns;
  every later ``sync_to_async`` raised "CurrentThreadExecutor already quit".
  The E5 browser matrix recorded that as a known failure (#3097). The bridge is
  reproduced here by running the POST view inside ``async_to_sync`` from a
  worker thread, as a sync middleware stack does.
- The SSE mount runs on the real stream request, so a replacement session for
  a vanished cookie is issued as a cookie by ``SessionMiddleware`` and must
  keep Django's default lifetime (review I-b).
"""

import asyncio
import json
import uuid

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user, get_user_model, login
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import path
from django.utils.functional import SimpleLazyObject

from djust import LiveView, event_handler
from djust.decorators import state
from djust.sse import DjustSSEMessageView, DjustSSEStreamView, _sse_sessions
from djust.tests._frames import legacy_type

pytestmark = pytest.mark.django_db(transaction=True)


class BackgroundPage(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root><span id='n'>{{ count }}</span></div>"
    count = state(0, persist="server")

    def mount(self, request, **kwargs):
        self.count = 0

    def get_context_data(self, **kwargs):
        return super().get_context_data(count=self.count, **kwargs)

    @event_handler()
    def increment(self):
        self.count += 1

    @event_handler()
    def spawn(self):
        self.start_async(self._work)

    def _work(self):
        return 10

    def handle_async_result(self, name, result=None, error=None):
        self.count += result


urlpatterns = [path("bg/", BackgroundPage.as_view())]


@pytest.fixture(autouse=True)
def staged(monkeypatch):
    monkeypatch.setattr(LiveView, "_validate_exposure_configuration", lambda self: None)
    with override_settings(ROOT_URLCONF=__name__, LIVEVIEW_ALLOWED_MODULES=["djust"], DEBUG=False):
        yield


def _request(method, url, body, key):
    factory = RequestFactory()
    if method == "GET":
        request = factory.get(url, data=body)
    else:
        request = factory.post(url, data=json.dumps(body), content_type="application/json")
    request.session = SessionStore(key)
    request.user = SimpleLazyObject(lambda: get_user(request))
    request.tenant = None
    return request


def _fresh_key():
    session = SessionStore()
    session.create()
    return session.session_key


async def _start(key):
    sid = str(uuid.uuid4())
    request = await sync_to_async(_request)(
        "GET",
        f"/djust/sse/{sid}/",
        {"view": __name__ + ".BackgroundPage", "_djust_url": "/bg/"},
        key,
    )
    response = await DjustSSEStreamView().get(request, session_id=sid)
    assert response.status_code == 200
    return _sse_sessions[sid]


def _drain(session):
    frames = []
    while not session.queue.empty():
        frame = session.queue.get_nowait()
        if frame is not None:
            frames.append(frame)
    return frames


def _post_through_a_sync_bridge(session, key, body):
    """Run the POST view the way a sync middleware stack does: in a worker
    thread, through ``async_to_sync``. Tasks it spawns inherit that bridge."""
    request = _request("POST", f"/djust/sse/{session.session_id}/message/", body, key)
    return async_to_sync(DjustSSEMessageView().post)(request, session_id=session.session_id)


async def test_sse_background_result_renders_after_the_post_returns():
    key = await sync_to_async(_fresh_key)()
    session = await _start(key)
    try:
        _drain(session)
        response = await sync_to_async(_post_through_a_sync_bridge)(
            session, key, {"type": "event", "event": "spawn", "params": {}}
        )
        assert response.status_code == 200
        frames = []
        for _ in range(500):
            frames.extend(_drain(session))
            if any(
                f.get("source") == "async" and legacy_type(f) in {"patch", "html_update"}
                for f in frames
            ) or any(f.get("type") == "error" for f in frames):
                break
            await asyncio.sleep(0.01)
        errors = [f for f in frames if f.get("type") == "error"]
        assert not errors, errors
        assert session.view_instance.count == 10
        assert any(
            f.get("source") == "async" and legacy_type(f) in {"patch", "html_update"}
            for f in frames
        ), frames
    finally:
        _sse_sessions.pop(session.session_id, None)


async def test_sse_shaped_mount_replaces_a_vanished_session_with_the_default_lifetime(settings):
    """Review I-b at the runtime: a mount on the REAL request (no scope, as SSE).

    The replacement is created in place on the request's own session, so
    ``SessionMiddleware`` would issue it as a cookie, and it keeps Django's
    default lifetime rather than the short one a WebSocket replacement gets.
    """
    from djust.runtime import ViewRuntime
    from djust.tests.test_runtime_state_save_tt_1894 import MockTransport

    def dead_request():
        dead = SessionStore()
        dead.create()
        key = dead.session_key
        dead.delete()
        return _request("GET", "/bg/", {}, key), key

    request, key = await sync_to_async(dead_request)()
    transport = MockTransport()
    transport.build_request = lambda: request
    runtime = ViewRuntime(transport)
    assert runtime.scope is None
    await runtime.dispatch_mount(
        {"type": "mount", "view": __name__ + ".BackgroundPage", "url": "/bg/"}
    )
    assert any(f.get("type") == "mount" for f in transport.sent), transport.sent
    replacement = request.session.session_key
    assert replacement and replacement != key
    assert request.session.modified, "SessionMiddleware must issue it as a cookie"
    assert request.session.get_expiry_age() == settings.SESSION_COOKIE_AGE


async def test_sse_stream_with_a_vanished_cookie_issues_a_default_lifetime_session(settings):
    """Review I-b end to end, through SessionMiddleware and the real stream view.

    The stream GET binds its owner before mounting, and that already replaces
    a vanished session (``sse.py`` owner binding saves a fresh one), so the
    browser gets a default-lifetime cookie, events work with it, and a later
    login keeps the default lifetime.
    """
    from djust._internal.exposure.sessions import server_state_adapter

    def dead_key():
        dead = SessionStore()
        dead.create()
        key = dead.session_key
        dead.delete()
        return key

    key = await sync_to_async(dead_key)()
    sid = str(uuid.uuid4())
    request = RequestFactory().get(
        f"/djust/sse/{sid}/", {"view": __name__ + ".BackgroundPage", "_djust_url": "/bg/"}
    )
    request.COOKIES[settings.SESSION_COOKIE_NAME] = key
    request.tenant = None

    async def stream(req):
        req.user = SimpleLazyObject(lambda: get_user(req))
        return await DjustSSEStreamView().get(req, session_id=sid)

    try:
        response = await SessionMiddleware(stream)(request)
        assert response.status_code == 200
        cookie = response.cookies.get(settings.SESSION_COOKIE_NAME)
        assert cookie is not None, "the SSE stream must issue the replacement session"
        replacement = cookie.value
        assert replacement and replacement != key
        assert int(cookie["max-age"]) == settings.SESSION_COOKIE_AGE

        # The replacement works for SSE events, which arrive with that cookie.
        session = _sse_sessions[sid]
        _drain(session)
        post = await sync_to_async(_request)(
            "POST",
            f"/djust/sse/{sid}/message/",
            {"type": "event", "event": "increment", "params": {}},
            replacement,
        )
        assert (await DjustSSEMessageView().post(post, session_id=sid)).status_code == 200
        frames = _drain(session)
        assert not [f for f in frames if f.get("type") == "error"], frames
        fresh = await sync_to_async(_request)("GET", "/bg/", {}, replacement)
        adapter = await sync_to_async(server_state_adapter)(BackgroundPage(), fresh)
        assert (await adapter.aload())["count"] == 1
    finally:
        _sse_sessions.pop(sid, None)

    # A later login with that cookie keeps Django's default lifetime.
    def log_in():
        user = get_user_model().objects.create_user(username="later", password="pw")
        req = RequestFactory().post("/login/")
        req.COOKIES[settings.SESSION_COOKIE_NAME] = replacement

        def view(r):
            login(r, user, backend="django.contrib.auth.backends.ModelBackend")
            return HttpResponse("ok")

        resp = SessionMiddleware(view)(req)
        return req.session.get_expiry_age(), int(
            resp.cookies[settings.SESSION_COOKIE_NAME]["max-age"]
        )

    age, max_age = await sync_to_async(log_in)()
    assert age == settings.SESSION_COOKIE_AGE
    assert max_age == settings.SESSION_COOKIE_AGE


def _through_a_sync_bridge(coro_factory):
    """Run a coroutine the way Django's sync-middleware adaption runs the SSE
    POST: from a worker thread, through ``async_to_sync``. Tasks it spawns
    inherit that bridge's asgiref executors, which die when it returns."""

    def run():
        async_to_sync(coro_factory)()

    return sync_to_async(run)()


async def test_child_background_result_renders_through_the_sync_bridge(monkeypatch, settings):
    """Review I-c of #3206: a CHILD view's start_async over SSE (#3097)."""
    from djust.tests.test_exposure_child_events import EventChild
    from djust.tests.test_exposure_child_events import mount as child_mount

    settings.DJUST_LIVE_RENDER_ALLOWED_MODULES = ["djust.tests.test_exposure_child_events"]
    done = {}

    @event_handler(parameter_policy="strict")
    def begin(self):
        def work():
            return 4

        self.start_async(work, name="w")

    def handle_async_result(self, name, result=None, error=None):
        done["result"] = result
        if result is not None:
            self.count = result

    monkeypatch.setattr(EventChild, "begin", begin, raising=False)
    monkeypatch.setattr(EventChild, "handle_async_result", handle_async_result, raising=False)
    runtime, transport, _ = await child_mount()
    transport.sent.clear()

    await _through_a_sync_bridge(
        lambda: runtime.dispatch_event({"event": "begin", "params": {"view_id": "menu"}, "ref": 7})
    )
    child = runtime.view_instance._get_child_view("menu")
    handles = tuple(getattr(child, "_async_task_handles", ()))
    await asyncio.wait_for(asyncio.gather(*handles, return_exceptions=True), 10)
    assert not transport.errors, transport.errors
    assert done == {"result": 4}
    assert child.count == 4
    assert any(legacy_type(f) == "embedded_update" for f in transport.sent), transport.sent


async def test_catch_up_delivers_through_the_sync_bridge():
    """Review I-d of #3206: the catch-up's own detach is load-bearing.

    The deferred turn runs through the bridge, so the catch-up task inherits
    the bridge's executors. Without detaching, its authorization hop fails and
    the user gets "State unavailable" instead of the promised update.
    """
    import time

    from djust.tests.test_exposure_runtime import RuntimeView, make_request, mount

    request = await sync_to_async(make_request)()
    runtime, transport = await mount(request, view_class=RuntimeView)
    transport.sent.clear()
    original = SessionStore.save
    calls = []

    def first_slow(self, *args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            time.sleep(0.2)
        return original(self, *args, **kwargs)

    with override_settings(
        LIVEVIEW_ALLOWED_MODULES=["djust"], DJUST_EXPLICIT_STATE_SAVE_TIMEOUT=0.05
    ):
        SessionStore.save = first_slow
        try:
            await _through_a_sync_bridge(
                lambda: runtime.dispatch_event(
                    {"type": "event", "event": "increment", "params": {}}
                )
            )
            assert runtime._explicit_catch_up is not None
            await asyncio.wait_for(runtime._explicit_catch_up, 10)
        finally:
            SessionStore.save = original
    assert [bool(e.get("transient")) for e in transport.errors] == [True], transport.errors
    assert [legacy_type(f) for f in transport.sent if f.get("source") == "async"] == ["html_update"]
