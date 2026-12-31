"""Tests for RecordLockMixin presence-aware record locking on LiveUpdateView (#4531)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import fakeredis
import pytest
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import RequestFactory

from djust.backends.memory import InMemoryPresenceBackend
from djust.backends.redis import RedisPresenceBackend
from djust.generic import LiveUpdateView
from djust.presence import PresenceManager
from djust.record_locking import RecordLockMixin, format_editors_message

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
