"""The server half of the offline queue (#4531), over the real transports.

A queued change is the event itself with an ``_offline`` entry, so each test
sends what the browser sends: over a WebSocket, and as the HTTP fallback POST.
"""

import json

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.test import RequestFactory

from djust import (
    LiveView,
    OfflineConflictError,
    OfflineQueueMixin,
    event_handler,
    offline_safe,
    state,
)
from djust.decorators import permission_required, rate_limit
from djust.pwa.offline_queue import RESULT_EVENT, _user_token

LOG: list = []


class QueueView(OfflineQueueMixin, LiveView):
    template = '<div dj-root dj-offline-queue="{{ offline_queue }}">{{ n }}</div>'
    login_required = False
    n = state(0)
    offline_safe_events = ("plain",)
    decision = "reject"
    saved_version = 1

    def get_offline_version(self):
        return type(self).saved_version

    def handle_offline_conflict(self, **conflict):
        LOG.append(("conflict", conflict["reason"], conflict["params"]))
        return type(self).decision

    @offline_safe
    @event_handler
    def add(self, by: int = 1):
        LOG.append(by)
        self.n += by

    @offline_safe
    @event_handler
    async def add_async(self, by: int = 1):
        LOG.append(("async", by))
        self.n += by

    @offline_safe
    @permission_required("auth.delete_group")
    @event_handler
    def remove(self):
        LOG.append("removed")

    @offline_safe
    @rate_limit(rate=0.001, burst=1, on_exceed="drop")
    @event_handler
    def limited(self):
        LOG.append("limited")

    @offline_safe
    @event_handler
    def broken(self):
        LOG.append("broken")
        raise ValueError("secret value")

    @offline_safe
    @event_handler
    def picky(self, by: int = 1):
        LOG.append(("picky", by))
        raise OfflineConflictError("taken")

    @event_handler
    def online_only(self):
        LOG.append("online_only")

    def plain(self):
        LOG.append("plain")


@pytest.fixture(autouse=True)
def clean(settings):
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    cache.clear()
    LOG.clear()
    QueueView.decision = "reject"
    QueueView.saved_version = 1
    yield
    cache.clear()


def _login(name):
    user = get_user_model().objects.create_user(name, password="x")
    session = SessionStore()
    session["_auth_user_id"] = str(user.pk)
    session["_auth_user_backend"] = "django.contrib.auth.backends.ModelBackend"
    session["_auth_user_hash"] = user.get_session_auth_hash()
    session.create()
    return user, session.session_key


def _token(user):
    view = QueueView()
    view.request = RequestFactory().get("/")
    view.request.user = user
    return _user_token(view)


class Socket:
    """A browser tab on a WebSocket."""

    def __init__(self, user, key):
        self.user, self.key = user, key

    async def __aenter__(self):
        from djust.websocket import LiveViewConsumer

        self.ws = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/live/")
        self.ws.scope["session"] = SessionStore(self.key)
        self.ws.scope["user"] = self.user
        assert (await self.ws.connect())[0]
        await self.ws.send_json_to(
            {"type": "mount", "protocol": 2, "view": f"{__name__}.QueueView", "url": "/"}
        )
        while (await self._frame())["type"] != "mount":
            pass
        return self

    async def __aexit__(self, *exc):
        await self.ws.disconnect()

    async def _frame(self):
        return await self.ws.receive_json_from(timeout=30)

    async def send(self, event, offline, params=None, ref=1):
        """The result push event's payload, or the error frame."""
        await self.ws.send_json_to(
            {
                "type": "event",
                "event": event,
                "ref": ref,
                "params": {**(params or {}), "_offline": offline},
            }
        )
        while True:
            frame = await self._frame()
            if frame["type"] == "error":
                return frame
            for effect in frame.get("effects", []):
                if effect.get("event") == RESULT_EVENT:
                    return effect["payload"]


def _post(user, key, event, offline, params=None):
    request = RequestFactory().post(
        "/",
        data=json.dumps({**(params or {}), "_offline": offline}),
        content_type="application/json",
        HTTP_X_DJUST_EVENT=event,
        HTTP_X_DJUST_PROTOCOL="2",
    )
    request.user = user
    request.session = SessionStore(key)
    request._dont_enforce_csrf_checks = True
    return QueueView.as_view()(request)


def _result(response):
    for effect in json.loads(response.content).get("effects", []):
        if effect.get("event") == RESULT_EVENT:
            return effect["payload"]
    raise AssertionError(response.content)


ID = "change-0001"
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.asyncio
async def test_a_queued_change_runs_once_across_tabs_and_reconnects():
    user, key = await sync_to_async(_login)("ann")
    change = {"id": ID, "user": _token(user), "base": 1}
    async with Socket(user, key) as tab:
        assert (await tab.send("add", change, {"by": 5}))["status"] == "applied"
        assert (await tab.send("add", change, {"by": 5}))["status"] == "duplicate"
    async with Socket(user, key) as other:
        assert (await other.send("add", change, {"by": 5}))["status"] == "duplicate"
    assert LOG == [5]


@pytest.mark.asyncio
async def test_every_check_of_an_ordinary_event_applies():
    user, key = await sync_to_async(_login)("ann")
    token = _token(user)
    async with Socket(user, key) as tab:
        denied = await tab.send("remove", {"id": ID, "user": token})
        assert (denied["type"], denied["code"]) == ("error", "permission_denied")
        # Listed in offline_safe_events, but not an event handler.
        assert (await tab.send("plain", {"id": ID, "user": token}))["type"] == "error"
        invalid = await tab.send("add", {"id": ID, "user": token}, {"by": "many"})
        assert invalid["validation_details"]
        first = await tab.send("limited", {"id": "limited-1", "user": token})
        assert first["status"] == "applied"
        second = await tab.send("limited", {"id": "limited-2", "user": token})
        assert second["code"] == "rate_limited"
    assert LOG == ["limited"]


@pytest.mark.asyncio
async def test_only_offline_safe_handlers_run():
    user, key = await sync_to_async(_login)("ann")
    async with Socket(user, key) as tab:
        answer = await tab.send("online_only", {"id": ID, "user": _token(user)})
    assert (answer["status"], answer["reason"]) == ("rejected", "not_allowed")
    assert LOG == []


@pytest.mark.asyncio
async def test_another_users_change_does_not_run():
    ann, _ = await sync_to_async(_login)("ann")
    bob, key = await sync_to_async(_login)("bob")
    async with Socket(bob, key) as tab:
        for token in (_token(ann), None, "x"):
            answer = await tab.send("add", {"id": ID, "user": token})
            assert (answer["status"], answer["reason"]) == ("rejected", "different_user")
    assert LOG == []


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [{}, "x", [], {"id": "a b"}, {"id": 5}, {"id": "x" * 65}, 0])
async def test_a_malformed_entry_never_runs_the_handler(offline):
    user, key = await sync_to_async(_login)("ann")
    async with Socket(user, key) as tab:
        assert (await tab.send("add", offline))["status"] == "rejected"
    assert LOG == []


@pytest.mark.asyncio
async def test_an_async_handler_runs_and_is_acknowledged():
    user, key = await sync_to_async(_login)("ann")
    change = {"id": ID, "user": _token(user)}
    async with Socket(user, key) as tab:
        assert (await tab.send("add_async", change, {"by": 2}))["status"] == "applied"
        assert (await tab.send("add_async", change, {"by": 2}))["status"] == "duplicate"
    assert LOG == [("async", 2)]


@pytest.mark.asyncio
async def test_a_raising_handler_gets_a_clear_answer_and_is_not_run_again():
    user, key = await sync_to_async(_login)("ann")
    change = {"id": ID, "user": _token(user)}
    async with Socket(user, key) as tab:
        assert (await tab.send("broken", change))["type"] == "error"
        again = await tab.send("broken", change)
        assert (again["status"], again["reason"]) == ("rejected", "handler_error")
        # What waits behind it goes on.
        assert (await tab.send("add", {**change, "id": "change-0002"}))["status"] == "applied"
    assert LOG == ["broken", 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision, status, ran",
    [
        ("reject", "rejected", []),
        ("nonsense", "rejected", []),
        ("retry", "retry", []),
        ("apply", "applied", [3]),
        ({"action": "apply", "params": {"by": "7"}}, "applied", [7]),
        ({"action": "apply", "params": {"nope": 1}}, "rejected", []),
    ],
)
async def test_a_change_to_older_data_asks_the_view(decision, status, ran):
    user, key = await sync_to_async(_login)("ann")
    QueueView.decision = decision
    QueueView.saved_version = 4
    change = {"id": ID, "user": _token(user), "base": 1}
    async with Socket(user, key) as tab:
        answer = await tab.send("add", change, {"by": 3})
        assert (answer["status"], answer["version"]) == (status, 4)
        assert LOG == [("conflict", "version_mismatch", {"by": 3}), *ran]
        if not ran:
            # Nothing was applied, so the change may come again.
            QueueView.saved_version = 1
            assert (await tab.send("add", change, {"by": 3}))["status"] == "applied"


@pytest.mark.asyncio
async def test_a_conflict_the_handler_reports_is_decided_once():
    user, key = await sync_to_async(_login)("ann")
    QueueView.decision = {"action": "apply", "params": {"by": 9}}
    async with Socket(user, key) as tab:
        answer = await tab.send("picky", {"id": ID, "user": _token(user)}, {"by": 3})
    assert (answer["status"], answer["reason"]) == ("rejected", "taken")
    assert LOG == [("picky", 3), ("conflict", "taken", {"by": 3}), ("picky", 9)]


class RunningCache:
    """Another process has taken the change and is not done."""

    def add(self, *args):
        return False

    def get(self, key):
        return {"state": "running"}


class DeadCache:
    def add(self, *args):
        raise ConnectionError("redis is away")


@pytest.mark.asyncio
@pytest.mark.parametrize("broken, reason", [(RunningCache, "running"), (DeadCache, "unavailable")])
async def test_a_change_that_cannot_be_claimed_is_asked_for_later(monkeypatch, broken, reason):
    user, key = await sync_to_async(_login)("ann")
    monkeypatch.setattr("djust.pwa.offline_queue.cache", broken())
    async with Socket(user, key) as tab:
        answer = await tab.send("add", {"id": ID, "user": _token(user)})
    assert (answer["status"], answer["reason"]) == ("retry", reason)
    assert LOG == []


def test_over_http_the_same_rules_apply():
    ann, key = _login("ann")
    bob, bob_key = _login("bob")
    change = {"id": ID, "user": _token(ann), "base": 1}

    assert _result(_post(ann, key, "add", change, {"by": 5}))["status"] == "applied"
    assert _result(_post(ann, key, "add", change, {"by": 5}))["status"] == "duplicate"
    assert _result(_post(bob, bob_key, "add", change))["reason"] == "different_user"
    assert _result(_post(ann, key, "online_only", change))["reason"] == "not_allowed"
    assert _post(ann, key, "remove", change).status_code == 403
    assert _post(ann, key, "plain", change).status_code == 400
    later = {**change, "id": "change-0002"}
    assert _result(_post(ann, key, "add_async", later))["status"] == "applied"
    assert LOG == [5, ("async", 1)]


def test_over_http_parameters_that_are_no_object_are_still_a_client_error():
    user, key = _login("ann")
    request = RequestFactory().post(
        "/",
        data=json.dumps({"event": "add", "params": ["_offline"]}),
        content_type="application/json",
        HTTP_X_DJUST_PROTOCOL="2",
    )
    request.user, request.session = user, SessionStore(key)
    request._dont_enforce_csrf_checks = True
    assert QueueView.as_view()(request).status_code == 400
    assert LOG == []


def test_the_page_names_events_user_and_version_without_the_users_id():
    user, key = _login("ann")
    request = RequestFactory().get("/")
    request.user, request.session = user, SessionStore(key)
    view = QueueView()
    view.setup(request)
    config = json.loads(view.get_context_data()["offline_queue"])
    assert config["events"] == [
        "add",
        "add_async",
        "broken",
        "limited",
        "picky",
        "plain",
        "remove",
    ]
    assert config["version"] == 1
    assert config["max_age"] == 7 * 86400
    assert config["user"] == _token(user) != _token(None)
    assert str(user.pk) != config["user"]
