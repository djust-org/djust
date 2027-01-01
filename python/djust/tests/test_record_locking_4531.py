"""Tests for RecordLockMixin presence-aware record locking on LiveUpdateView (#4531)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import fakeredis
import pytest
from asgiref.sync import sync_to_async
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import RequestFactory, override_settings
from django.urls import path

from djust.backends.memory import InMemoryPresenceBackend
from djust.backends.redis import RedisPresenceBackend
from djust.generic import LiveUpdateView
from djust.presence import PresenceManager
from djust.record_locking import RecordLockMixin, format_editors_message
from djust.testing import open_live_page

pytestmark = pytest.mark.django_db


class _GroupForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ["name"]


class AdvisoryGroupUpdateView(RecordLockMixin, LiveUpdateView):
    model = Group
    form_class = _GroupForm
    record_lock_mode = "advisory"

    def has_object_permission(self, request, obj):
        return True


class ExclusiveGroupUpdateView(RecordLockMixin, LiveUpdateView):
    model = Group
    form_class = _GroupForm
    record_lock_mode = "exclusive"
    allow_lock_takeover = True

    def has_object_permission(self, request, obj):
        return True


class RestrictedTakeoverUpdateView(ExclusiveGroupUpdateView):
    allow_lock_takeover = False


def _make_request(user):
    req = RequestFactory().get("/")
    req.user = user
    req.session = SimpleNamespace(session_key=f"sess-{user.pk}")
    return req


def _mount_ws(view_cls, user, obj, ws_id):
    view = view_cls()
    view._websocket_session_id = ws_id
    req = _make_request(user)
    view.request = req
    view.kwargs = {"pk": obj.pk}
    view.mount(req)
    return view


@pytest.fixture
def fresh_presence():
    cache.clear()  # kept lock claims; user and record ids repeat between tests
    backend = InMemoryPresenceBackend(timeout=60)
    with patch.object(PresenceManager, "_backend", return_value=backend):
        yield backend


def test_format_editors_message_variants():
    assert format_editors_message([]) == ""
    assert (
        format_editors_message([{"name": "Alice"}], mode="advisory")
        == "Alice is editing this record"
    )
    assert (
        format_editors_message([{"name": "Alice", "editing_field": "title"}], mode="advisory")
        == "Alice is editing title"
    )
    assert (
        format_editors_message([{"name": "Alice"}, {"name": "Bob"}], mode="advisory")
        == "Alice and Bob are editing this record"
    )
    assert (
        format_editors_message(
            [{"name": "Alice"}, {"name": "Bob"}, {"name": "Cara"}, {"name": "Dan"}],
            mode="advisory",
        )
        == "Alice, Bob, and 2 others are editing this record"
    )
    assert (
        format_editors_message(
            [{"name": "Alice"}],
            mode="exclusive",
            lock_holder={"name": "Alice"},
            locked_by_other=True,
        )
        == "Alice is editing this record (read-only)"
    )


def test_invalid_record_lock_mode_raises():
    with pytest.raises(ValueError, match="record_lock_mode"):

        class BadLockView(RecordLockMixin, LiveUpdateView):
            model = Group
            fields = ["name"]
            record_lock_mode = "invalid"


def test_advisory_mode_shows_other_editors_and_allows_save(fresh_presence):
    User = get_user_model()
    alice = User.objects.create_user(username="alice", first_name="Alice", password="x")
    bob = User.objects.create_user(username="bob", first_name="Bob", password="x")
    grp = Group.objects.create(name="Engineering")

    view_a = _mount_ws(AdvisoryGroupUpdateView, alice, grp, "ws-a")
    ctx_a = view_a.get_context_data()
    # Sole editor: no peer banner.
    assert ctx_a["record_lock"]["other_editors"] == []
    assert ctx_a["record_lock"]["message"] == ""

    # Bob opens the same record.
    view_b = _mount_ws(AdvisoryGroupUpdateView, bob, grp, "ws-b")
    ctx_b = view_b.get_context_data()
    assert len(ctx_b["record_lock"]["other_editors"]) == 1
    assert ctx_b["record_lock"]["message"] == "Alice is editing this record"
    assert ctx_b["record_lock"]["locked_by_other"] is False

    # Alice focuses the "name" field -> Bob sees field-level indicator.
    view_a.set_editing_field(field="name")
    view_b._on_presence_change()
    assert view_b.get_context_data()["record_lock"]["message"] == "Alice is editing name"

    # Advisory mode still allows Bob to save.
    form = _GroupForm(data={"name": "Platform"}, instance=grp)
    assert form.is_valid()
    view_b.form_valid(form)
    grp.refresh_from_db()
    assert grp.name == "Platform"

    # Cleanup
    view_a.untrack_presence()
    view_b.untrack_presence()


def test_exclusive_mode_blocks_non_holder_supports_takeover_and_auto_release(fresh_presence):
    User = get_user_model()
    alice = User.objects.create_user(username="alice", first_name="Alice", password="x")
    bob = User.objects.create_user(username="bob", first_name="Bob", password="x")
    grp = Group.objects.create(name="Billing")

    view_a = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    view_b = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b")

    lock_a = view_a.get_context_data()["record_lock"]
    lock_b = view_b.get_context_data()["record_lock"]
    assert lock_a["is_lock_holder"] is True
    assert lock_a["locked_by_other"] is False
    assert lock_b["is_lock_holder"] is False
    assert lock_b["locked_by_other"] is True
    assert lock_b["can_take_over"] is True
    assert "Alice is editing this record" in lock_b["message"]

    # Rendered LiveUpdateView template includes accessible alert banner and disables submit.
    from django.template.loader import render_to_string

    html_b = render_to_string(
        "djust/generic/form.html", {**view_b.get_context_data(), "view": view_b}
    )
    assert 'role="alert"' in html_b
    assert "Alice is editing this record (read-only)" in html_b
    assert 'dj-click="take_over_lock"' in html_b
    assert " disabled>" in html_b

    # Bob's form_valid() is refused while Alice holds the lock.
    pushed_b = []
    view_b.push_event = lambda ev, payload=None: pushed_b.append((ev, payload))
    form_b = _GroupForm(data={"name": "Stolen"}, instance=grp)
    assert form_b.is_valid()
    view_b.form_valid(form_b)
    grp.refresh_from_db()
    assert grp.name == "Billing"
    assert "Cannot save: Alice" in view_b.error_message
    assert any(ev == "record_lock:blocked" for ev, _ in pushed_b)

    # Bob takes over the lock -> Bob can now save, Alice becomes locked out.
    view_b.take_over_lock()
    view_a._on_presence_change()
    assert view_b.get_context_data()["record_lock"]["is_lock_holder"] is True
    assert view_a.get_context_data()["record_lock"]["locked_by_other"] is True

    form_b2 = _GroupForm(data={"name": "Finance"}, instance=grp)
    assert form_b2.is_valid()
    view_b.form_valid(form_b2)
    grp.refresh_from_db()
    assert grp.name == "Finance"

    # Bob disconnects -> Alice automatically regains the lock!
    view_b.untrack_presence()
    view_a._on_presence_change()
    lock_a_after = view_a.get_context_data()["record_lock"]
    assert lock_a_after["is_lock_holder"] is True
    assert lock_a_after["locked_by_other"] is False
    assert lock_a_after["other_editors"] == []

    view_a.untrack_presence()


def test_exclusive_mode_respects_allow_lock_takeover_false(fresh_presence):
    User = get_user_model()
    alice = User.objects.create_user(username="alice", first_name="Alice", password="x")
    bob = User.objects.create_user(username="bob", first_name="Bob", password="x")
    grp = Group.objects.create(name="Legal")

    view_a = _mount_ws(RestrictedTakeoverUpdateView, alice, grp, "ws-a")
    view_b = _mount_ws(RestrictedTakeoverUpdateView, bob, grp, "ws-b")

    assert view_b.get_context_data()["record_lock"]["can_take_over"] is False
    view_b.take_over_lock()
    assert view_b.get_context_data()["record_lock"]["locked_by_other"] is True
    assert "do not have permission" in view_b.error_message

    view_a.untrack_presence()
    view_b.untrack_presence()


def test_record_lock_isolates_different_records_and_works_on_redis_presence():
    cache.clear()
    fake_client = fakeredis.FakeRedis(decode_responses=True)
    redis_backend = object.__new__(RedisPresenceBackend)
    redis_backend._client = fake_client
    redis_backend._prefix = "test:presence"
    redis_backend._timeout = 60
    from djust.backends.redis import CleanupThrottle

    redis_backend._cleanup_throttle = CleanupThrottle(30)

    User = get_user_model()
    alice = User.objects.create_user(username="alice", first_name="Alice", password="x")
    bob = User.objects.create_user(username="bob", first_name="Bob", password="x")
    g1 = Group.objects.create(name="Rec-1")
    g2 = Group.objects.create(name="Rec-2")

    with patch.object(PresenceManager, "_backend", return_value=redis_backend):
        v1 = _mount_ws(ExclusiveGroupUpdateView, alice, g1, "ws-1")
        v2 = _mount_ws(ExclusiveGroupUpdateView, bob, g2, "ws-2")
        # Different records -> neither locks the other!
        assert v1.get_presence_key() != v2.get_presence_key()
        assert v1.get_context_data()["record_lock"]["other_editors"] == []
        assert v2.get_context_data()["record_lock"]["other_editors"] == []

        # Bob joins record 1 on Redis backend -> sees Alice's lock across processes.
        v1_bob = _mount_ws(ExclusiveGroupUpdateView, bob, g1, "ws-3")
        assert v1_bob.get_context_data()["record_lock"]["locked_by_other"] is True
        assert "Alice" in v1_bob.get_context_data()["record_lock"]["message"]

        v1.untrack_presence()
        v2.untrack_presence()
        v1_bob.untrack_presence()


def _people():
    User = get_user_model()
    return (
        User.objects.create_user(username="alice", first_name="Alice", password="x"),
        User.objects.create_user(username="bob", first_name="Bob", password="x"),
    )


def test_next_holder_gets_the_saved_record_not_their_old_form(fresh_presence):
    alice, bob = _people()
    grp = Group.objects.create(name="v1")
    view_a = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    view_b = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b")
    view_a.submit_form(name="v2 by Alice")
    view_a.untrack_presence()

    view_b._on_presence_change()
    context = view_b.get_context_data()
    assert context["record_lock"]["is_lock_holder"] is True
    assert context["form_data"]["name"] == "v2 by Alice"
    view_b.submit_form(**view_b.form_data)
    grp.refresh_from_db()
    assert grp.name == "v2 by Alice"


def test_save_from_a_form_older_than_the_record_is_refused(fresh_presence):
    alice, _ = _people()
    grp = Group.objects.create(name="v1")
    view = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    Group.objects.filter(pk=grp.pk).update(name="v2 elsewhere")

    view.submit_form(name="typed over v1")
    grp.refresh_from_db()
    assert grp.name == "v2 elsewhere"
    assert "changed after you opened it" in view.error_message
    assert view.form_data["name"] == "v2 elsewhere"

    # The form is current now, so the next save goes through, and so does one after it.
    view.submit_form(name="v3")
    view.submit_form(name="v4")
    grp.refresh_from_db()
    assert grp.name == "v4"


def test_save_of_a_deleted_record_does_not_bring_it_back(fresh_presence):
    alice, _ = _people()
    grp = Group.objects.create(name="v1")
    view = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    Group.objects.filter(pk=grp.pk).delete()
    view.submit_form(name="again")
    assert not Group.objects.exists()
    assert "was deleted" in view.error_message


def test_a_change_outside_the_form_does_not_refuse_the_save(fresh_presence):
    alice, _ = _people()
    grp = Group.objects.create(name="v1")
    view = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    grp.user_set.add(alice)
    view.submit_form(name="v2")
    grp.refresh_from_db()
    assert grp.name == "v2"


def test_takeover_survives_reconnect_and_second_tab(fresh_presence):
    alice, bob = _people()
    grp = Group.objects.create(name="v1")
    view_a = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    view_b = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b")
    view_b.take_over_lock()

    second_tab = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b2")
    assert view_a.get_record_lock_state()["locked_by_other"] is True
    view_b.untrack_presence()
    second_tab.untrack_presence()

    # The connection drops: Alice is offered the lock, and Bob comes back to it.
    view_a._on_presence_change()
    assert view_a.get_context_data()["record_lock"]["is_lock_holder"] is True
    back = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b3")
    assert back.get_record_lock_state()["is_lock_holder"] is True
    assert view_a.get_record_lock_state()["locked_by_other"] is True


def test_editor_who_typed_after_getting_the_lock_keeps_it(fresh_presence):
    alice, bob = _people()
    grp = Group.objects.create(name="v1")
    view_a = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a")
    view_b = _mount_ws(ExclusiveGroupUpdateView, bob, grp, "ws-b")
    view_a.untrack_presence()
    view_b._on_presence_change()
    view_b.validate_field(field_name="name", value="Bob is typing")
    view_b.get_context_data()

    back = _mount_ws(ExclusiveGroupUpdateView, alice, grp, "ws-a2")
    assert back.get_record_lock_state()["locked_by_other"] is True
    assert view_b.get_record_lock_state()["is_lock_holder"] is True


def test_email_address_is_not_shown_to_peers(fresh_presence):
    User = get_user_model()
    ann = User.objects.create_user(username="ann@example.com", password="x")
    grp = Group.objects.create(name="v1")
    view = _mount_ws(AdvisoryGroupUpdateView, ann, grp, "ws-a")
    assert view.get_editor_meta()["name"] == "Another editor"


class _PlainHttpView(ExclusiveGroupUpdateView):
    template = "<div dj-root><i>{{ form_data.name }}</i><b>{{ error_message }}</b></div>"
    template_name = None
    login_required = False


def _http(method, grp, session=None, event="", params=None, tab=""):
    factory = RequestFactory()
    if method == "GET":
        request = factory.get("/")
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.save()
    else:
        request = factory.post(
            "/",
            data=json.dumps({"event": event, "params": params or {}}),
            content_type="application/json",
            HTTP_X_DJUST_EVENT=event,
            HTTP_X_DJUST_TAB=tab,
        )
        request.session = session
    request.user = AnonymousUser()
    return request, _PlainHttpView.as_view()(request, pk=grp.pk)


def test_old_form_is_refused_over_the_http_fallback_too(fresh_presence):
    grp = Group.objects.create(name="v1")
    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        request, page = _http("GET", grp)
        tab = re.search(rb'name="djust-tab" content="([^"]+)"', page.content)[1].decode()
        Group.objects.filter(pk=grp.pk).update(name="v2 elsewhere")
        _, response = _http("POST", grp, request.session, "submit_form", {"name": "over v1"}, tab)
        grp.refresh_from_db()
        assert grp.name == "v2 elsewhere", response.content
        assert b"changed after you opened it" in response.content
        _http("POST", grp, request.session, "submit_form", {"name": "v3"}, tab)
        grp.refresh_from_db()
        assert grp.name == "v3"


urlpatterns = [path("lock/<int:pk>/", ExclusiveGroupUpdateView.as_view())]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@override_settings(ROOT_URLCONF=__name__, LIVEVIEW_ALLOWED_MODULES=[__name__])
async def test_two_real_connections_hand_the_lock_over(fresh_presence):
    """Page loads and sockets: lock, save, hand over, and save again."""
    alice, bob = await sync_to_async(_people)()
    grp = await Group.objects.acreate(name="v1")
    url = f"/lock/{grp.pk}/"
    live_a = await (await sync_to_async(open_live_page)(url, user=alice)).connect(timeout=30)
    live_b = await (await sync_to_async(open_live_page)(url, user=bob)).connect(timeout=30)
    try:
        await live_b.send_event("submit_form", {"name": "Bob while locked"})
        assert (await Group.objects.aget(pk=grp.pk)).name == "v1"
        await live_a.send_event("submit_form", {"name": "v2 by Alice"})
        assert (await Group.objects.aget(pk=grp.pk)).name == "v2 by Alice"
    finally:
        await live_a.disconnect()
    try:
        # Bob's page gets the lock and the saved values in one push.
        pushed = json.dumps(await live_b.receive(("render", "patch", "html_update"), timeout=10))
        assert "v2 by Alice" in pushed
        # Without it, text typed into the locked form would stay in the browser.
        assert '"reset_form": true' in pushed
        assert "read-only" not in pushed
        await live_b.send_event("submit_form", {"name": "v3 by Bob"})
        assert (await Group.objects.aget(pk=grp.pk)).name == "v3 by Bob"
    finally:
        await live_b.disconnect()
