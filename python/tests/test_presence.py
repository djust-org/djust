"""
Tests for the presence tracking system
"""

import pytest
import time
from unittest.mock import Mock, patch

from django.core.cache import cache

from djust.presence import (
    PresenceManager,
    PresenceMixin,
    LiveCursorMixin,
    CursorTracker,
    PRESENCE_TIMEOUT,
    anonymous_presence_id,
)
from djust.backends.registry import reset_presence_backend, set_presence_backend
from djust.backends.memory import InMemoryPresenceBackend


class FakeCache:
    """Fake cache implementation for testing"""

    def __init__(self):
        self._cache = {}

    def get(self, key, default=None):
        return self._cache.get(key, default)

    def set(self, key, value, timeout=None):
        self._cache[key] = value

    def delete(self, key):
        if key in self._cache:
            del self._cache[key]

    def clear(self):
        self._cache.clear()


class FakeUser:
    """Fake user for testing"""

    def __init__(self, username="testuser", user_id=1):
        self.username = username
        self.id = user_id
        self.is_authenticated = True


class FakeAnonymousUser:
    """Fake anonymous user"""

    def __init__(self):
        self.is_authenticated = False


class FakeSession:
    """Fake session"""

    def __init__(self, session_key="test_session_123"):
        self.session_key = session_key


class FakeRequest:
    """Fake request for testing"""

    def __init__(self, user=None):
        self.user = user or FakeUser()
        self.session = FakeSession()


class FakeView:
    """Fake view for testing mixins"""

    exposure_policy = "explicit"

    def __init__(self, ws_session_id: str = "test_ws"):
        # Call parent __init__ methods if they exist
        if hasattr(super(), "__init__"):
            super().__init__()
        self.request = FakeRequest()
        # #1612 — PresenceMixin.track_presence no-ops without
        # _websocket_session_id. Default to a non-None value so existing
        # tests (which pre-date the guard) keep proceeding through track.
        if ws_session_id is not None:
            self._websocket_session_id = ws_session_id


# Mock cache globally for tests
fake_cache = FakeCache()


@pytest.fixture(autouse=True)
def clear_cache():
    """Reset presence backend AND the Django cache before each test.

    `fake_cache` above is a local double that nothing installs, and the
    presence backend is a separate store — but `CursorTracker` reads and
    writes `django.core.cache.cache` (see `CursorTracker.get_cursors`), a
    LocMemCache global to the worker process and shared by every test that
    lands in it. Clearing the other two therefore isolated everything except
    the cursors.

    That left a cursor written under `document:123` by one test visible to
    the next test using the same presence key, so
    `test_untrack_presence_removes_cursor` — which untracks its OWN user and
    asserts the group is then empty — sees the leftover and reads 1 == 0.

    It stayed green only because pytest-xdist happened to deal those tests to
    different worker processes. Re-balancing CI's shards (#2584) put them on
    one worker and it failed immediately; `-n 4` reproduces it locally, `-n
    auto` on a 12-core machine does not. Nothing about the ordering was ever
    guaranteed, so this is a latent isolation bug, not a consequence of the
    split.
    """
    fake_cache.clear()
    cache.clear()
    backend = InMemoryPresenceBackend(timeout=PRESENCE_TIMEOUT)
    set_presence_backend(backend)
    yield
    fake_cache.clear()
    cache.clear()
    reset_presence_backend()


@pytest.fixture
def user():
    """Create a test user"""
    return FakeUser()


@pytest.fixture
def request_factory():
    """Request factory for creating mock requests"""

    class FakeRequestFactory:
        def get(self, path):
            return FakeRequest()

    return FakeRequestFactory()


class TestPresenceManager:
    """Test the PresenceManager class"""

    def test_presence_group_name(self):
        """Test presence group name generation"""
        assert PresenceManager.presence_group_name("document_123") == "djust_presence_document_123"
        # A key a group name can't hold is hashed, so it shares a group with no other key.
        hashed = PresenceManager.presence_group_name("document:123")
        assert hashed.startswith("djust_presence.") and len(hashed) < 100

    def test_join_and_list(self):
        """Test that join creates a presence record retrievable via list"""
        presence_key = "document:test_cache"
        PresenceManager.join_presence(presence_key, "u1", {"name": "User 1"})
        presences = PresenceManager.list_presences(presence_key)
        assert len(presences) == 1
        assert presences[0]["id"] == "u1"

    def test_join_presence(self):
        """Test joining a presence group"""
        presence_key = "document:123"
        user_id = "user1"
        meta = {"name": "Test User", "color": "#ff0000"}

        # Join presence
        presence_data = PresenceManager.join_presence(presence_key, user_id, meta)

        assert presence_data["id"] == user_id
        assert presence_data["meta"] == meta
        assert "joined_at" in presence_data

        # Check presence is stored
        presences = PresenceManager.list_presences(presence_key)
        assert len(presences) == 1
        assert presences[0]["id"] == user_id

    def test_leave_presence(self):
        """Test leaving a presence group"""
        presence_key = "document:123"
        user_id = "user1"
        meta = {"name": "Test User"}

        # Join then leave
        PresenceManager.join_presence(presence_key, user_id, meta)
        presence_data = PresenceManager.leave_presence(presence_key, user_id)

        assert presence_data is not None
        assert presence_data["id"] == user_id

        # Check presence is removed
        presences = PresenceManager.list_presences(presence_key)
        assert len(presences) == 0

    def test_presence_count(self):
        """Test presence count"""
        presence_key = "document:123"

        assert PresenceManager.presence_count(presence_key) == 0

        # Add users
        PresenceManager.join_presence(presence_key, "user1", {"name": "User 1"})
        PresenceManager.join_presence(presence_key, "user2", {"name": "User 2"})

        assert PresenceManager.presence_count(presence_key) == 2

    def test_presence_cleanup_stale(self):
        """Test cleanup of stale presences"""

        # Use a backend with very short timeout
        backend = InMemoryPresenceBackend(timeout=0)
        set_presence_backend(backend)

        presence_key = "document:123"
        user_id = "user1"
        meta = {"name": "Test User"}

        # Join presence
        PresenceManager.join_presence(presence_key, user_id, meta)

        # Manually set heartbeat to old timestamp
        backend._heartbeats[(presence_key, user_id)] = time.time() - 100

        # List presences should clean up stale ones
        presences = PresenceManager.list_presences(presence_key)
        assert len(presences) == 0


class TestPresenceMixin:
    """Test the PresenceMixin class"""

    def test_presence_key_formatting(self):
        """Test presence key formatting with view attributes"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "document:{doc_id}"

            def __init__(self):
                super().__init__()
                self.doc_id = "123"

        view = TestView()
        assert view.get_presence_key() == "document:123"

    def test_presence_key_default(self):
        """Test default presence key generation"""

        class TestView(FakeView, PresenceMixin):
            pass

        view = TestView()
        key = view.get_presence_key()
        assert "TestView" in key

    def test_track_presence_authenticated_user(self, user, request_factory):
        """Test tracking presence with authenticated user"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "test_view"

        request = FakeRequest(user)

        view = TestView()
        view.request = request

        # Mock the handle_presence_join method
        view.handle_presence_join = Mock()

        view.track_presence(meta={"color": "#ff0000"})

        assert view._presence_tracked is True
        assert view._presence_user_id == str(user.id)
        assert view.handle_presence_join.called

        # Check presence in manager
        presences = view.list_presences()
        assert len(presences) == 1
        # An explicit view adds nothing to what peers see (ADR-038 D-c): only the meta passed.
        assert presences[0]["meta"] == {"color": "#ff0000"}

    def test_track_presence_anonymous_user(self, request_factory):
        """Test tracking presence with anonymous user"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "test_view"

        request = FakeRequest(FakeAnonymousUser())
        request.session = FakeSession("test_session_123")

        view = TestView()
        view.request = request

        view.track_presence()

        assert view._presence_tracked is True
        # An opaque per-session id, never the session key itself.
        assert view._presence_user_id == anonymous_presence_id("test_session_123")
        assert "test_session_123" not in view._presence_user_id

        # Check presence in manager
        presences = view.list_presences()
        assert len(presences) == 1

    def test_untrack_presence(self, user, request_factory):
        """Test untracking presence"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "test_view"

        request = FakeRequest(user)

        view = TestView()
        view.request = request

        # Mock the handle_presence_leave method
        view.handle_presence_leave = Mock()

        # Track then untrack
        view.track_presence()
        view.untrack_presence()

        assert view._presence_tracked is False
        assert view._presence_user_id is None
        assert view.handle_presence_leave.called

        # Check presence is removed
        presences = view.list_presences()
        assert len(presences) == 0

    def test_presence_count(self, user, request_factory):
        """Test presence count method"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "test_view"

        request = FakeRequest(user)

        view = TestView()
        view.request = request

        assert view.presence_count() == 0

        view.track_presence()
        assert view.presence_count() == 1

        view.untrack_presence()
        assert view.presence_count() == 0

    @patch("djust.presence.get_channel_layer")
    @patch("djust.presence.async_to_sync")
    def test_broadcast_to_presence(
        self, mock_async_to_sync, mock_get_channel_layer, user, request_factory
    ):
        """Test broadcasting to presence group"""
        mock_channel_layer = Mock()
        mock_get_channel_layer.return_value = mock_channel_layer
        mock_group_send = Mock()
        mock_async_to_sync.return_value = mock_group_send

        class TestView(FakeView, PresenceMixin):
            presence_key = "test_view"

        request = FakeRequest(user)

        view = TestView()
        view.request = request

        view.broadcast_to_presence("test_event", {"message": "hello"})

        mock_group_send.assert_called_once()
        # Check the group name and message
        call_args = mock_group_send.call_args[0]
        assert call_args[0] == "djust_presence_test_view"
        assert call_args[1]["type"] == "presence_event"
        assert call_args[1]["event"] == "test_event"
        assert call_args[1]["payload"]["message"] == "hello"


class TestCursorTracker:
    """Test the CursorTracker class"""

    def test_update_cursor(self):
        """Test updating cursor position"""
        presence_key = "document:123"
        user_id = "user1"

        CursorTracker.update_cursor(presence_key, user_id, 100, 200, {"color": "#ff0000"})

        cursors = CursorTracker.get_cursors(presence_key)
        assert user_id in cursors
        assert cursors[user_id]["x"] == 100
        assert cursors[user_id]["y"] == 200
        assert cursors[user_id]["meta"]["color"] == "#ff0000"

    def test_remove_cursor(self):
        """Test removing cursor"""
        presence_key = "document:123"
        user_id = "user1"

        # Add then remove cursor
        CursorTracker.update_cursor(presence_key, user_id, 100, 200)
        CursorTracker.remove_cursor(presence_key, user_id)

        cursors = CursorTracker.get_cursors(presence_key)
        assert user_id not in cursors

    def test_cursor_cleanup(self):
        """Test cleanup of stale cursors"""
        presence_key = "document:123"
        user_id = "user1"

        # Manually add stale cursor
        cache_key = CursorTracker.cursor_cache_key(presence_key)
        old_time = time.time() - CursorTracker.CURSOR_TIMEOUT - 10
        cursors = {user_id: {"x": 100, "y": 200, "timestamp": old_time, "meta": {}}}
        fake_cache.set(cache_key, cursors)

        # Get cursors should clean up stale ones
        active_cursors = CursorTracker.get_cursors(presence_key)
        assert len(active_cursors) == 0


class TestLiveCursorMixin:
    """Test the LiveCursorMixin class"""

    @patch("djust.presence.get_channel_layer")
    @patch("djust.presence.async_to_sync")
    def test_update_cursor_position(
        self, mock_async_to_sync, mock_get_channel_layer, user, request_factory
    ):
        """Test updating cursor position with broadcasting"""
        mock_channel_layer = Mock()
        mock_get_channel_layer.return_value = mock_channel_layer
        mock_group_send = Mock()
        mock_async_to_sync.return_value = mock_group_send

        class TestView(FakeView, LiveCursorMixin):
            presence_key = "document:123"

        request = FakeRequest(user)

        view = TestView()
        view.request = request
        view.track_presence(meta={"name": user.username, "color": "#ff0000"})

        view.update_cursor_position(150, 250)

        # Check cursor was stored
        cursors = view.get_cursors()
        user_id = str(user.id)
        assert user_id in cursors
        assert cursors[user_id]["x"] == 150
        assert cursors[user_id]["y"] == 250

        # Check broadcast was called
        mock_group_send.assert_called_once()

    @patch("djust.presence.get_channel_layer")
    @patch("djust.presence.async_to_sync")
    def test_handle_cursor_move(
        self, mock_async_to_sync, mock_get_channel_layer, user, request_factory
    ):
        """Test cursor move handler"""
        mock_channel_layer = Mock()
        mock_get_channel_layer.return_value = mock_channel_layer
        mock_group_send = Mock()
        mock_async_to_sync.return_value = mock_group_send

        class TestView(FakeView, LiveCursorMixin):
            presence_key = "document:123"

        request = FakeRequest(user)

        view = TestView()
        view.request = request
        view.track_presence()

        view.handle_cursor_move(75, 125)

        cursors = view.get_cursors()
        user_id = str(user.id)
        assert cursors[user_id]["x"] == 75
        assert cursors[user_id]["y"] == 125

    @patch("djust.presence.get_channel_layer")
    @patch("djust.presence.async_to_sync")
    def test_untrack_presence_removes_cursor(
        self, mock_async_to_sync, mock_get_channel_layer, user, request_factory
    ):
        """Test that untracking presence also removes cursor"""
        mock_channel_layer = Mock()
        mock_get_channel_layer.return_value = mock_channel_layer
        mock_group_send = Mock()
        mock_async_to_sync.return_value = mock_group_send

        class TestView(FakeView, LiveCursorMixin):
            presence_key = "document:123"

        request = FakeRequest(user)

        view = TestView()
        view.request = request
        view.track_presence()
        view.update_cursor_position(100, 100)

        # Check cursor exists
        cursors = view.get_cursors()
        assert len(cursors) > 0

        # Untrack presence
        view.untrack_presence()

        # Check cursor is removed
        cursors = view.get_cursors()
        assert len(cursors) == 0


class TestPresenceIntegration:
    """Integration tests for presence system"""

    def test_multiple_users_same_presence_group(self, request_factory):
        """Test multiple users in the same presence group"""

        class TestView(FakeView, PresenceMixin):
            presence_key = "document:123"

        # Create two users
        user1 = FakeUser(username="user1", user_id=1)
        user2 = FakeUser(username="user2", user_id=2)

        # Create two view instances
        request1 = FakeRequest(user1)
        view1 = TestView()
        view1.request = request1

        request2 = FakeRequest(user2)
        view2 = TestView()
        view2.request = request2

        # Track presence for both users
        view1.track_presence(meta={"color": "#ff0000"})
        view2.track_presence(meta={"color": "#00ff00"})

        # Both views should see 2 users
        assert view1.presence_count() == 2
        assert view2.presence_count() == 2

        presences1 = view1.list_presences()
        presences2 = view2.list_presences()

        assert len(presences1) == 2
        assert len(presences2) == 2

        # User IDs should match
        user_ids = {p["id"] for p in presences1}
        assert str(user1.id) in user_ids
        assert str(user2.id) in user_ids

    def test_presence_isolation_between_groups(self, request_factory):
        """Test that presence groups are isolated"""
        user = FakeUser(username="testuser")
        request = FakeRequest(user)

        class View1(FakeView, PresenceMixin):
            presence_key = "document:123"

        class View2(FakeView, PresenceMixin):
            presence_key = "document:456"

        view1 = View1()
        view1.request = request
        view1.track_presence()

        view2 = View2()
        view2.request = request
        view2.track_presence()

        # Each view should only see its own presence
        assert view1.presence_count() == 1
        assert view2.presence_count() == 1

        view1.untrack_presence()

        # view1 should now be empty, view2 should still have the user
        assert view1.presence_count() == 0
        assert view2.presence_count() == 1
