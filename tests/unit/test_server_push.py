"""Tests for server-push API (#230)."""

import asyncio
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from djust import LiveView, event_handler, state
from djust.push import push_to_view, apush_to_view


# ---------------------------------------------------------------------------
# push_to_view / apush_to_view
# ---------------------------------------------------------------------------


class TestPushToView:
    """Test the public push_to_view API."""

    @patch("djust.push.get_channel_layer")
    def test_push_state(self, mock_get_layer):
        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        push_to_view("myapp.views.DashboardView", state={"count": 42})

        layer.group_send.assert_called_once_with(
            "djust_view_myapp_views_DashboardView",
            {
                "type": "server_push",
                "state": {"count": 42},
                "handler": None,
                "payload": None,
                "group": "djust_view_myapp_views_DashboardView",  # #3252
                "sender_channel": None,  # #1677: None outside an event handler
                "share_id": ANY,  # one push, one render (djust._internal.render.shared_render)
            },
        )

    @patch("djust.push.get_channel_layer")
    def test_push_handler(self, mock_get_layer):
        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        push_to_view(
            "myapp.views.ChatView",
            handler="on_new_message",
            payload={"text": "hi"},
        )

        layer.group_send.assert_called_once()
        msg = layer.group_send.call_args[0][1]
        assert msg["handler"] == "on_new_message"
        assert msg["payload"] == {"text": "hi"}

    def test_push_invalid_view_path(self):
        with pytest.raises(ValueError, match="Invalid view_path"):
            push_to_view("", state={"x": 1})

    def test_push_invalid_view_path_no_dots(self):
        with pytest.raises(ValueError, match="Invalid view_path"):
            push_to_view("NoDots", state={"x": 1})

    @pytest.mark.asyncio
    async def test_apush_invalid_view_path(self):
        with pytest.raises(ValueError, match="Invalid view_path"):
            await apush_to_view("bad path!", state={"x": 1})

    @pytest.mark.asyncio
    @patch("djust.push.get_channel_layer")
    async def test_apush_to_view(self, mock_get_layer):
        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        await apush_to_view("app.views.V", state={"x": 1})

        layer.group_send.assert_awaited_once_with(
            "djust_view_app_views_V",
            {
                "type": "server_push",
                "state": {"x": 1},
                "handler": None,
                "payload": None,
                "group": "djust_view_app_views_V",  # #3252
                "sender_channel": None,  # #1677
                "share_id": ANY,  # one push, one render (djust._internal.render.shared_render)
            },
        )


# ---------------------------------------------------------------------------
# Consumer: server_push handler
# ---------------------------------------------------------------------------


class PushTarget(LiveView):
    """The view a server push is applied to."""

    exposure_policy = "explicit"
    template = "<div dj-root>{{ count }} {{ label }} {{ x }}</div>"
    count = state(0)
    label = state("")
    x = state(0)

    @event_handler()
    def on_msg(self, text: str):
        self.log.append(text)

    def handle_tick(self):
        pass


@pytest.fixture(autouse=True)
def _allow_this_module(settings):
    """The consumer mounts this module's view by dotted path."""
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]


@pytest.mark.django_db(transaction=True)
class TestServerPushHandler:
    """Test LiveViewConsumer.server_push channel handler."""

    async def _make_consumer(self):
        """A consumer that really mounted ``PushTarget``, with its render and sends pinned."""
        from djust.tests._live_session import amount_on_consumer
        from djust.websocket import LiveViewConsumer

        consumer = LiveViewConsumer()
        consumer.use_binary = False
        consumer.send = AsyncMock()
        view = await amount_on_consumer(consumer, f"{__name__}.PushTarget")
        # The mount advanced the wire version and armed recovery; start from none.
        consumer._last_sent_version = 0
        consumer._recovery_html = None
        consumer._recovery_version = 0
        view.render_with_diff = MagicMock(return_value=("<div>ok</div>", '[{"op":"replace"}]', 2))
        consumer._send_update = AsyncMock()
        return consumer

    @pytest.mark.asyncio
    async def test_applies_state(self):
        consumer = await self._make_consumer()
        event = {"state": {"count": 10, "label": "hi"}, "handler": None, "payload": None}

        await consumer.server_push(event)

        assert consumer.view_instance.count == 10
        assert consumer.view_instance.label == "hi"
        consumer._send_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_calls_handle_prefixed_handler(self):
        consumer = await self._make_consumer()
        consumer.view_instance.handle_msg = MagicMock()
        event = {"state": None, "handler": "handle_msg", "payload": {"text": "yo"}}

        await consumer.server_push(event)

        consumer.view_instance.handle_msg.assert_called_once_with(text="yo")

    @pytest.mark.asyncio
    async def test_calls_event_handler_decorated(self):

        consumer = await self._make_consumer()
        call_log = []
        consumer.view_instance.log = call_log
        event = {"state": None, "handler": "on_msg", "payload": {"text": "yo"}}

        await consumer.server_push(event)

        assert call_log == ["yo"]
        consumer._send_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blocks_arbitrary_handler(self):
        consumer = await self._make_consumer()
        # A plain function (no _djust_decorators)
        call_log = []

        def dangerous_method():
            call_log.append("called")

        consumer.view_instance.dangerous_method = dangerous_method
        event = {"state": None, "handler": "dangerous_method", "payload": {}}

        await consumer.server_push(event)

        # Should NOT have been called — not handle_* and not @event_handler
        assert call_log == []
        # Render still happens (state may have changed)
        consumer._send_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_view_instance(self):
        consumer = await self._make_consumer()
        consumer.view_instance = None

        # Should not raise
        await consumer.server_push({"state": {"x": 1}})

    @pytest.mark.asyncio
    async def test_stores_recovery_html_after_broadcast(self):
        """After a broadcast-triggered render, _recovery_html and
        _recovery_version must be updated so a later `request_html`
        recovery (triggered by a failed VDOM patch on the client) has
        fresh HTML to serve. See #1202.

        Regression: previously only handle_event set _recovery_html.
        If a session received only broadcasts after mount, _recovery_html
        stayed None, request_html returned `recoverable=false`, and the
        client force-reloaded the page.
        """
        consumer = await self._make_consumer()
        consumer.view_instance.render_with_diff = MagicMock(
            return_value=("<div>rendered-after-push</div>", '[{"op":"replace"}]', 42)
        )

        await consumer.server_push({"state": {"x": 1}, "handler": None, "payload": None})

        assert consumer._recovery_html == "<div>rendered-after-push</div>"
        # #1788: _recovery_version is the CONSUMER-owned wire version (1 after a
        # single push), decoupled from the Rust version (42).
        assert consumer._recovery_version == 1

    @pytest.mark.asyncio
    async def test_recovery_html_refreshed_across_multiple_pushes(self):
        """Consecutive pushes must each refresh _recovery_html so a stale
        render from an earlier broadcast isn't served on a later recovery."""
        consumer = await self._make_consumer()
        # #1788: NON-sequential Rust versions (10, 20, 30) prove the recovery
        # version tracks the CONSUMER counter (1, 2, 3 across three pushes).
        consumer.view_instance.render_with_diff = MagicMock(
            side_effect=[
                ("<div>first</div>", '[{"op":"replace","v":"first"}]', 10),
                ("<div>second</div>", '[{"op":"replace","v":"second"}]', 20),
                ("<div>third</div>", '[{"op":"replace","v":"third"}]', 30),
            ]
        )

        for _ in range(3):
            await consumer.server_push({"state": {"x": 1}, "handler": None, "payload": None})

        assert consumer._recovery_html == "<div>third</div>"
        # Consumer counter after 3 pushes == 3 (decoupled from Rust version 30).
        assert consumer._recovery_version == 3

    @pytest.mark.asyncio
    async def test_full_html_fallback_refreshes_recovery_html(self):
        """None means baseline loss, not a no-op (which returns an empty list)."""
        consumer = await self._make_consumer()
        consumer._recovery_html = "<div>previously-good</div>"
        consumer._recovery_version = 7
        consumer._last_sent_version = 7
        consumer.view_instance._strip_comments_and_whitespace = lambda html: html
        consumer.view_instance._extract_liveview_content = lambda html: html

        # The differ cannot produce patches without its previous baseline.
        consumer.view_instance.render_with_diff = MagicMock(
            return_value=("<div>fresh</div>", None, 1)
        )

        await consumer.server_push({"state": {"x": 1}, "handler": None, "payload": None})

        assert consumer._recovery_html == "<div>fresh</div>"
        assert consumer._recovery_version == 8
        consumer._send_update.assert_awaited_once()
        sent = consumer._send_update.await_args.kwargs
        assert (sent["html"], sent["version"], sent["broadcast"], sent["source"]) == (
            "<div>fresh</div>",
            8,
            True,
            "broadcast",
        )


# ---------------------------------------------------------------------------
# Group join / leave
# ---------------------------------------------------------------------------


class TestGroupJoinLeave:
    """Test that mount joins and disconnect leaves the view group."""

    @pytest.mark.asyncio
    async def test_disconnect_leaves_group(self):
        from djust.websocket import LiveViewConsumer

        consumer = LiveViewConsumer()
        consumer._view_group = "djust_view_app_views_MyView"
        consumer._tick_task = None
        consumer._client_ip = None
        consumer.view_instance = None
        consumer.channel_name = "test-channel"
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_discard = AsyncMock()

        await consumer.disconnect(1000)

        consumer.channel_layer.group_discard.assert_any_call(
            "djust_view_app_views_MyView", "test-channel"
        )

    @pytest.mark.asyncio
    async def test_disconnect_cancels_tick(self):
        from djust.websocket import LiveViewConsumer

        consumer = LiveViewConsumer()
        consumer._view_group = None
        consumer._client_ip = None
        consumer.view_instance = None
        consumer.channel_name = "test-channel"
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_discard = AsyncMock()

        # Create a real cancelled future so `await self._tick_task` works
        fut = asyncio.get_event_loop().create_future()
        fut.cancel()
        consumer._tick_task = fut

        await consumer.disconnect(1000)

        assert consumer._tick_task is None


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------


class TestTick:
    """Test the _run_tick loop."""

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_tick_calls_handle_tick(self):
        from djust.tests._live_session import amount_on_consumer
        from djust.websocket import LiveViewConsumer

        consumer = LiveViewConsumer()
        consumer.use_binary = False
        consumer.send = AsyncMock()
        view = await amount_on_consumer(consumer, f"{__name__}.PushTarget")
        view.handle_tick = MagicMock()
        view.render_with_diff = MagicMock(return_value=("<div/>", "[]", 1))
        consumer._send_update = AsyncMock()

        # Run tick once then cancel
        call_count = 0
        original_sleep = asyncio.sleep

        async def fake_sleep(t):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError()
            await original_sleep(0)

        with patch("asyncio.sleep", side_effect=fake_sleep):
            await consumer._run_tick(100)

        view.handle_tick.assert_called_once()
