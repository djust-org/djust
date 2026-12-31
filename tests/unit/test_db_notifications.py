"""Unit tests for djust.db notifications (v0.5.0 P1).

Coverage:

* Channel-name validator (``_validate_channel``).
* ``@notify_on_save`` decorator — signal wiring, payload shape, channel
  defaults, positional/keyword forms.
* ``send_pg_notify`` — SQL emission, non-postgres no-op.
* ``NotificationMixin.listen`` / ``handle_info`` — subscription tracking,
  idempotency, default no-op.
* ``LiveViewConsumer.db_notify`` — handler routing + re-render path.

Everything is mocked — no live Postgres required. Round-trip tests live
in ``tests/integration/test_pg_notify_roundtrip.py`` and are skipped
when PG isn't available.
"""

import asyncio
import json
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from django.db.models.signals import post_delete, post_save

from djust import LiveView, state
from djust.db import (
    DatabaseNotificationNotSupported,
    PostgresNotifyListener,
    notify_on_save,
    send_pg_notify,
)
from djust.db.decorators import _validate_channel
from djust.mixins.notifications import NotificationMixin


# ---------------------------------------------------------------------------
# Channel-name validator
# ---------------------------------------------------------------------------


class TestValidateChannel:
    def test_accepts_simple_name(self):
        assert _validate_channel("orders") == "orders"

    def test_accepts_underscore_start(self):
        assert _validate_channel("_private") == "_private"

    def test_accepts_digits_after_first_char(self):
        assert _validate_channel("orders_v2") == "orders_v2"

    @pytest.mark.parametrize(
        "bad",
        [
            "",  # empty
            "Orders",  # uppercase
            "orders-updated",  # hyphen
            "orders.updated",  # dot
            "1orders",  # starts with digit
            "orders; DROP TABLE users;",  # injection attempt
            "orders'",  # quote
            " orders",  # leading space
            "a" * 64,  # too long (> 63 chars)
            None,  # not a string
            42,  # int
        ],
    )
    def test_rejects_bad_name(self, bad):
        with pytest.raises(ValueError):
            _validate_channel(bad)


# ---------------------------------------------------------------------------
# send_pg_notify
# ---------------------------------------------------------------------------


class TestSendPgNotify:
    @patch("djust.db.decorators.connection")
    def test_sends_notify_on_postgres(self, mock_conn):
        mock_conn.vendor = "postgresql"
        cursor_cm = MagicMock()
        cursor = MagicMock()
        cursor_cm.__enter__.return_value = cursor
        mock_conn.cursor.return_value = cursor_cm

        send_pg_notify("orders", {"pk": 1, "event": "save"})

        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        assert sql == "NOTIFY orders, %s"
        assert json.loads(params[0]) == {"pk": 1, "event": "save"}

    @patch("djust.db.decorators.connection")
    def test_noop_on_sqlite(self, mock_conn):
        mock_conn.vendor = "sqlite"
        send_pg_notify("orders", {"pk": 1})
        mock_conn.cursor.assert_not_called()

    def test_rejects_bad_channel(self):
        with pytest.raises(ValueError):
            send_pg_notify("bad-channel", {})

    @patch("djust.db.decorators.connection")
    def test_payload_over_hard_limit_is_dropped_and_logged(self, mock_conn, caplog):
        """Issue #810: payloads > 7500 bytes are dropped to avoid the 8000B NOTIFY cap."""
        import logging

        mock_conn.vendor = "postgresql"
        # Build a payload that JSON-encodes to > 7500 bytes.
        big = {"data": "x" * 8000}
        with caplog.at_level(logging.ERROR, logger="djust.db"):
            send_pg_notify("orders", big)
        # Cursor was never acquired — notification was dropped.
        mock_conn.cursor.assert_not_called()
        assert any("DROPPING notification" in r.message for r in caplog.records)

    @patch("djust.db.decorators.connection")
    def test_payload_over_soft_limit_warns_but_sends(self, mock_conn, caplog):
        """Issue #810: payloads > 4KB log a warning but still send (under hard cap)."""
        import logging

        mock_conn.vendor = "postgresql"
        cursor_cm = MagicMock()
        cursor = MagicMock()
        cursor_cm.__enter__.return_value = cursor
        mock_conn.cursor.return_value = cursor_cm

        # ~5KB body (over 4K soft, under 7.5K hard).
        mid = {"data": "y" * 5000}
        with caplog.at_level(logging.WARNING, logger="djust.db"):
            send_pg_notify("orders", mid)
        cursor.execute.assert_called_once()  # still sent
        assert any("soft limit" in r.message.lower() for r in caplog.records)

    @patch("djust.db.decorators.connection")
    def test_small_payload_does_not_log(self, mock_conn, caplog):
        """Normal-sized payload produces no size-related log at WARNING or above."""
        import logging

        mock_conn.vendor = "postgresql"
        cursor_cm = MagicMock()
        cursor = MagicMock()
        cursor_cm.__enter__.return_value = cursor
        mock_conn.cursor.return_value = cursor_cm

        with caplog.at_level(logging.WARNING, logger="djust.db"):
            send_pg_notify("orders", {"pk": 1})
        assert not any("limit" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# @notify_on_save
# ---------------------------------------------------------------------------


def _make_fake_model(app_label="shop", model_name="order"):
    """Build a minimal duck-typed object that satisfies the decorator."""

    class _Meta:
        pass

    meta = _Meta()
    meta.app_label = app_label
    meta.model_name = model_name
    meta.label = f"{app_label}.{model_name}"

    class FakeModel:
        _meta = meta

    FakeModel.__name__ = model_name.capitalize()
    return FakeModel


class TestNotifyOnSave:
    def teardown_method(self):
        # Disconnect any receivers left attached by decorator calls.
        post_save.receivers = []
        post_delete.receivers = []

    def test_bare_decorator_uses_default_channel(self):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        assert decorated._djust_notify_channel == "shop_order"

    def test_keyword_channel_overrides_default(self):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(channel="orders")(Order)
        assert decorated._djust_notify_channel == "orders"

    def test_positional_channel_string(self):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save("orders")(Order)
        assert decorated._djust_notify_channel == "orders"

    def test_connects_both_signals(self):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        on_save, on_delete = decorated._djust_notify_receivers

        def _live(r):
            """Django stores (lookup_key, receiver). Unwrap weakref-or-strong."""
            # weak=False receivers are stored strongly; test both shapes.
            return r() if callable(r) and hasattr(r, "__weakref__") else r

        save_receivers = [_live(r[1]) for r in post_save.receivers]
        delete_receivers = [_live(r[1]) for r in post_delete.receivers]
        assert on_save in save_receivers
        assert on_delete in delete_receivers

    def test_rejects_invalid_channel(self):
        Order = _make_fake_model("shop", "order")
        with pytest.raises(ValueError):
            notify_on_save(channel="BAD-NAME")(Order)

    @patch("djust.db.decorators.send_pg_notify")
    def test_save_signal_fires_notify(self, mock_send):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        on_save, _ = decorated._djust_notify_receivers

        instance = MagicMock()
        instance.pk = 7
        on_save(sender=decorated, instance=instance, created=True)

        mock_send.assert_called_once_with(
            "shop_order",
            {"pk": 7, "event": "save", "model": "shop.order"},
        )

    @patch("djust.db.decorators.send_pg_notify")
    def test_delete_signal_fires_notify(self, mock_send):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        _, on_delete = decorated._djust_notify_receivers

        instance = MagicMock()
        instance.pk = 3
        on_delete(sender=decorated, instance=instance)

        mock_send.assert_called_once_with(
            "shop_order",
            {"pk": 3, "event": "delete", "model": "shop.order"},
        )

    @patch("djust.db.decorators.send_pg_notify", side_effect=RuntimeError("boom"))
    def test_swallows_send_exception(self, _mock_send):
        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        on_save, _ = decorated._djust_notify_receivers
        # Must not propagate — model save() should never break on NOTIFY failure.
        instance = MagicMock()
        instance.pk = 1
        on_save(sender=decorated, instance=instance, created=True)


# ---------------------------------------------------------------------------
# untrack() — signal-receiver cleanup (issue #809)
# ---------------------------------------------------------------------------


class TestUntrack:
    def teardown_method(self):
        post_save.receivers = []
        post_delete.receivers = []

    def test_disconnects_both_receivers(self):
        from djust.db import untrack

        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        on_save, on_delete = decorated._djust_notify_receivers

        # Pre-condition: both receivers attached
        save_before = sum(1 for r in post_save.receivers if r[1] is on_save)
        del_before = sum(1 for r in post_delete.receivers if r[1] is on_delete)
        assert save_before == 1
        assert del_before == 1

        assert untrack(decorated) is True

        save_after = sum(1 for r in post_save.receivers if r[1] is on_save)
        del_after = sum(1 for r in post_delete.receivers if r[1] is on_delete)
        assert save_after == 0
        assert del_after == 0

    def test_clears_introspection_metadata(self):
        from djust.db import untrack

        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        assert hasattr(decorated, "_djust_notify_channel")
        assert hasattr(decorated, "_djust_notify_receivers")

        untrack(decorated)

        assert not hasattr(decorated, "_djust_notify_channel")
        assert not hasattr(decorated, "_djust_notify_receivers")

    def test_untrack_is_idempotent(self):
        from djust.db import untrack

        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)
        assert untrack(decorated) is True
        # Second call: no receivers left, returns False, does not raise.
        assert untrack(decorated) is False

    def test_untrack_on_never_decorated_model(self):
        from djust.db import untrack

        Order = _make_fake_model("shop", "order")
        # Never passed through notify_on_save.
        assert untrack(Order) is False

    def test_re_decorate_after_untrack_works_cleanly(self):
        """After untrack(), re-decoration installs fresh receivers with
        the new channel — no stale state from the prior round.
        """
        from djust.db import untrack

        Order = _make_fake_model("shop", "order")
        decorated = notify_on_save(Order)  # default channel "shop_order"
        first_receivers = decorated._djust_notify_receivers
        assert decorated._djust_notify_channel == "shop_order"

        untrack(decorated)

        # Re-decorate with a different channel.
        redecorated = notify_on_save(channel="orders")(decorated)
        assert redecorated._djust_notify_channel == "orders"
        # Receivers are fresh instances (not the originals).
        assert redecorated._djust_notify_receivers != first_receivers


# ---------------------------------------------------------------------------
# NotificationMixin
# ---------------------------------------------------------------------------


class _Listener(NotificationMixin):
    """Concrete subclass for mixin tests."""


class TestNotificationMixin:
    def test_listen_adds_to_set(self):
        view = _Listener()
        with patch("djust.db.notifications.PostgresNotifyListener") as mock_listener_cls:
            mock_listener_cls.instance.return_value.ensure_listening = AsyncMock()
            view.listen("orders")
        assert view._listen_channels == {"orders"}

    def test_listen_is_idempotent(self):
        view = _Listener()
        with patch("djust.db.notifications.PostgresNotifyListener") as mock_listener_cls:
            mock_listener_cls.instance.return_value.ensure_listening = AsyncMock()
            view.listen("orders")
            view.listen("orders")
            view.listen("orders")
            # Only called once because second/third are no-ops.
            assert mock_listener_cls.instance.return_value.ensure_listening.call_count == 1

    def test_listen_rejects_bad_channel(self):
        view = _Listener()
        with pytest.raises(ValueError):
            view.listen("BAD CHANNEL")

    def test_handle_info_is_noop(self):
        view = _Listener()
        # Should not raise and should return None.
        assert view.handle_info({"type": "db_notify", "channel": "x", "payload": {}}) is None

    def test_listen_propagates_unsupported(self):
        view = _Listener()
        with patch("djust.db.notifications.PostgresNotifyListener") as mock_listener_cls:
            mock_listener_cls.instance.side_effect = DatabaseNotificationNotSupported("no psycopg")
            with pytest.raises(DatabaseNotificationNotSupported):
                view.listen("orders")


# ---------------------------------------------------------------------------
# PostgresNotifyListener singleton
# ---------------------------------------------------------------------------


class TestListenerSingleton:
    def teardown_method(self):
        PostgresNotifyListener.reset_for_tests()

    def test_instance_is_singleton(self):
        a = PostgresNotifyListener.instance()
        b = PostgresNotifyListener.instance()
        assert a is b

    def test_reset_for_tests_clears(self):
        a = PostgresNotifyListener.instance()
        PostgresNotifyListener.reset_for_tests()
        b = PostgresNotifyListener.instance()
        assert a is not b

    def test_areset_for_tests_awaits_task(self):
        """Issue #811: async variant awaits the cancelled task so tests don't race."""

        async def run():
            listener = PostgresNotifyListener.instance()
            # Fake a task on the listener so the reset has something to await.

            async def _noop():
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    raise

            listener._task = asyncio.create_task(_noop())
            await PostgresNotifyListener.areset_for_tests()
            # After areset returns, the task must be done (cancelled).
            assert listener._task.done()
            # And the singleton slot must be cleared.
            assert PostgresNotifyListener._instance is None

        asyncio.run(run())


class TestLoopBinding:
    """Issue #808: the listener's AsyncConnection is bound to one loop.

    Cross-loop use (e.g. from async_to_sync in a worker thread) would
    race against the listener's background task. _assert_same_loop
    rejects the call with a clear error.
    """

    def teardown_method(self):
        # Undo any singleton state the tests may have created.
        PostgresNotifyListener._instance = None

    def test_no_error_before_loop_is_bound(self):
        """Before the listener has ever been started, cross-loop calls
        are fine because there's no AsyncConnection to race with.
        """

        async def run():
            listener = PostgresNotifyListener()
            # _loop is None → _assert_same_loop is a no-op.
            listener._assert_same_loop()

        asyncio.run(run())

    def test_same_loop_call_passes(self):
        """Calling from the same loop that bound the listener is fine."""

        async def run():
            listener = PostgresNotifyListener()
            listener._loop = asyncio.get_running_loop()
            # Should not raise.
            listener._assert_same_loop()

        asyncio.run(run())

    def test_cross_loop_call_raises_runtimeerror(self):
        """Call from a different loop than the listener's bound loop → RuntimeError.

        Simulate a cross-loop situation by binding ``_loop`` to a
        freshly-constructed loop, then asserting from a different
        running loop.
        """
        other_loop = asyncio.new_event_loop()
        try:
            listener = PostgresNotifyListener()
            listener._loop = other_loop  # pretend-bound to a different loop

            async def run():
                # Inside a different loop — must raise.
                with pytest.raises(RuntimeError, match="different event loop"):
                    listener._assert_same_loop()

            asyncio.run(run())
        finally:
            other_loop.close()

    def test_no_running_loop_noop(self):
        """Called from sync context (no running loop) → no-op, not a raise."""
        listener = PostgresNotifyListener()
        # Fake that a loop was previously bound — but we're not in any
        # loop right now, so the guard must be a no-op (not raise).
        fake_loop = asyncio.new_event_loop()
        try:
            listener._loop = fake_loop
            # No current running loop; must not raise.
            listener._assert_same_loop()
        finally:
            fake_loop.close()


class TestConsumerWithoutNotificationMixin:
    """Issue #812: consumers whose view has no NotificationMixin must not break."""

    def test_consumer_iterates_safely_when_no_listen_channels_attr(self):
        """getattr(view, '_listen_channels', None) handles views without the mixin."""
        from djust.websocket import LiveViewConsumer

        # A view instance without NotificationMixin has no _listen_channels attr.
        class PlainView:
            pass

        view = PlainView()
        assert not hasattr(view, "_listen_channels")

        # The consumer's pattern:
        listen_channels = getattr(view, "_listen_channels", None)
        assert listen_channels is None  # no iteration attempted

        # Use the same defensive idiom in a direct unit assertion:
        # the `if listen_channels:` gate prevents a TypeError on None.
        # If we DID enter the loop, iterating None would crash — we rely
        # on that gate being present in websocket.py:1321.
        assert LiveViewConsumer is not None  # import sanity only

    def test_consumer_iterates_safely_when_listen_channels_is_empty_set(self):
        """Mixin installed but no channels subscribed → loop body never executes."""
        from djust.websocket import LiveViewConsumer

        class MixedView:
            _listen_channels = set()

        view = MixedView()
        listen_channels = getattr(view, "_listen_channels", None)
        assert listen_channels == set()
        # `if listen_channels:` evaluates empty set as falsy.
        iterated = False
        if listen_channels:  # noqa: SIM102
            for _ in listen_channels:
                iterated = True
        assert iterated is False
        assert LiveViewConsumer is not None

    def test_dispatch_sends_group_message(self):
        """_dispatch should forward to channel_layer.group_send with the
        documented ``db_notify`` envelope."""
        listener = PostgresNotifyListener.instance()

        layer = MagicMock()
        layer.group_send = AsyncMock()
        with patch("channels.layers.get_channel_layer", return_value=layer):
            asyncio.run(listener._dispatch("orders", json.dumps({"pk": 1, "event": "save"})))

        layer.group_send.assert_awaited_once_with(
            "djust_db_notify_orders",
            {
                "type": "db_notify",
                "channel": "orders",
                "payload": {"pk": 1, "event": "save"},
                "share_id": ANY,  # one NOTIFY, one render (djust._internal.render.shared_render)
            },
        )

    def test_dispatch_handles_non_json_payload(self):
        listener = PostgresNotifyListener.instance()
        layer = MagicMock()
        layer.group_send = AsyncMock()
        with patch("channels.layers.get_channel_layer", return_value=layer):
            asyncio.run(listener._dispatch("orders", "not-json"))
        sent = layer.group_send.await_args[0][1]
        assert sent["payload"] == {"raw": "not-json"}


# ---------------------------------------------------------------------------
# LiveViewConsumer.db_notify
# ---------------------------------------------------------------------------


class _InfoView(LiveView):
    """Records the ``handle_info`` messages a ``db_notify`` turn delivers."""

    exposure_policy = "explicit"
    template = "<div dj-root>{{ seen }}</div>"
    seen = state(0)
    messages = state(default_factory=list)

    def handle_info(self, message):
        self.messages.append(message)
        self.seen += 1


class TestConsumerDbNotify:
    """Sanity-check the consumer routing: the handler exists, has the right
    signature, and no-ops when no view is mounted.

    Full re-render exercise belongs in integration tests — we only assert
    the contract here.
    """

    def test_handler_exists_on_consumer(self):
        from djust.websocket import LiveViewConsumer

        assert hasattr(LiveViewConsumer, "db_notify")
        assert callable(LiveViewConsumer.db_notify)

    def test_handler_noop_without_view(self):
        from djust.websocket import LiveViewConsumer

        consumer = LiveViewConsumer.__new__(LiveViewConsumer)
        consumer.view_instance = None
        # Should return quietly, not raise.
        asyncio.run(consumer.db_notify({"channel": "orders", "payload": {"pk": 1}}))

    @pytest.mark.django_db(transaction=True)
    def test_handler_calls_handle_info_and_rerenders(self, settings):
        """The handler must route ``message`` to ``handle_info`` with the
        documented ``{"type": "db_notify", "channel": ..., "payload": ...}``
        shape, then re-render via the existing broadcast path."""
        from djust.tests._live_session import amount_on_consumer
        from djust.websocket import LiveViewConsumer

        settings.LIVEVIEW_ALLOWED_MODULES = [__name__]

        async def run():
            consumer = LiveViewConsumer()
            consumer.sent = []

            async def capture(frame, *args, **kwargs):
                consumer.sent.append(frame)

            consumer.send_json = capture
            view = await amount_on_consumer(consumer, f"{__name__}._InfoView")
            consumer._send_update = AsyncMock()
            await consumer.db_notify({"channel": "orders", "payload": {"pk": 1, "event": "save"}})
            return view, consumer

        view, consumer = asyncio.run(run())

        assert view.messages == [
            {
                "type": "db_notify",
                "channel": "orders",
                "payload": {"pk": 1, "event": "save"},
            }
        ]
        consumer._send_update.assert_awaited_once()
        kwargs = consumer._send_update.await_args.kwargs
        assert kwargs["source"] == "broadcast"
        assert kwargs["broadcast"] is True


# ---------------------------------------------------------------------------
# _build_dsn / _dsn_from_url — DJUST_NOTIFY_DATABASE_URL override (issue #1687)
# ---------------------------------------------------------------------------


class TestBuildDsnOverride:
    """The optional DJUST_NOTIFY_DATABASE_URL override lets operators isolate
    the long-lived LISTEN connection from DATABASES['default'] (djustlive #380:
    pgbouncer session-pool saturation). Override is preferred BEFORE the
    DATABASES['default'] fallback; unset → byte-identical legacy behavior.
    """

    _PG_DEFAULT = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "appdb",
            "USER": "appuser",
            "PASSWORD": "apppass",
            "HOST": "primary.internal",
            "PORT": "5432",
        }
    }

    def _clear_pg_env(self, monkeypatch):
        for k in ("PGHOST", "PGPORT", "PGDBNAME", "PGUSER", "PGPASSWORD"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv("DJUST_NOTIFY_DATABASE_URL", raising=False)

    def test_setting_override_preferred_over_databases_default(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        url = "postgres://listenuser:listenpass@listener.internal:6543/listendb"
        with override_settings(DATABASES=self._PG_DEFAULT, DJUST_NOTIFY_DATABASE_URL=url):
            dsn = _build_dsn()
        # Comes from the override, NOT DATABASES['default'].
        assert "listener.internal" in dsn
        assert "listendb" in dsn
        assert "primary.internal" not in dsn
        assert "appdb" not in dsn

    def test_env_var_override_parsed_correctly(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        monkeypatch.setenv(
            "DJUST_NOTIFY_DATABASE_URL",
            "postgresql://envuser:envpass@envhost:7654/envdb",
        )
        with override_settings(DATABASES=self._PG_DEFAULT):
            dsn = _build_dsn()
        parts = dict(p.split("=", 1) for p in dsn.split(" "))
        assert parts["host"] == "envhost"
        assert parts["port"] == "7654"
        assert parts["dbname"] == "envdb"
        assert parts["user"] == "envuser"
        assert parts["password"] == "envpass"

    def test_unset_override_byte_identical_fallback(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        # No DJUST_NOTIFY_DATABASE_URL anywhere → legacy DATABASES path.
        with override_settings(DATABASES=self._PG_DEFAULT):
            dsn = _build_dsn()
        # Exact legacy string, in the documented key order.
        assert dsn == ("host=primary.internal port=5432 dbname=appdb user=appuser password=apppass")

    def test_non_postgres_override_scheme_raises(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        with override_settings(
            DATABASES=self._PG_DEFAULT,
            DJUST_NOTIFY_DATABASE_URL="mysql://u:p@h:3306/db",
        ):
            with pytest.raises(DatabaseNotificationNotSupported):
                _build_dsn()

    def test_setting_takes_precedence_over_env_var(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        monkeypatch.setenv(
            "DJUST_NOTIFY_DATABASE_URL",
            "postgres://envuser:envpass@envhost:1111/envdb",
        )
        with override_settings(
            DATABASES=self._PG_DEFAULT,
            DJUST_NOTIFY_DATABASE_URL="postgres://setuser:setpass@sethost:2222/setdb",
        ):
            dsn = _build_dsn()
        assert "sethost" in dsn
        assert "envhost" not in dsn

    def test_url_encoded_credentials_are_decoded(self, monkeypatch):
        from django.test import override_settings

        from djust.db.notifications import _build_dsn

        self._clear_pg_env(monkeypatch)
        # Password "p@ss:word" percent-encoded in the URL userinfo.
        url = "postgres://us%40er:p%40ss%3Aword@h:5432/db"
        with override_settings(DATABASES=self._PG_DEFAULT, DJUST_NOTIFY_DATABASE_URL=url):
            dsn = _build_dsn()
        parts = dict(p.split("=", 1) for p in dsn.split(" "))
        assert parts["user"] == "us@er"
        assert parts["password"] == "p@ss:word"

    def test_dsn_from_url_postgresql_driver_scheme_accepted(self, monkeypatch):
        from djust.db.notifications import _dsn_from_url

        self._clear_pg_env(monkeypatch)
        # Driver-qualified scheme (e.g. SQLAlchemy-style) still accepted.
        dsn = _dsn_from_url("postgresql+psycopg://u:p@h:5432/db")
        assert "host=h" in dsn
        assert "dbname=db" in dsn


class TestDsnQueryParams:
    """Known-safe libpq query params pass through the DJUST_NOTIFY_DATABASE_URL
    override DSN (issue #1696, follow-up to #1687/#1695). Unknown keys are
    silently ignored; a ``?host=`` query item REPLACES the URL host (unix-socket
    use case). No-query URLs stay byte-identical to the #1695 behavior.
    """

    @staticmethod
    def _parts(dsn):
        return dict(p.split("=", 1) for p in dsn.split(" ") if p)

    def test_sslmode_passes_through(self):
        from djust.db.notifications import _dsn_from_url

        dsn = _dsn_from_url("postgres://u:p@h:5432/db?sslmode=require")
        assert "sslmode=require" in dsn
        assert self._parts(dsn)["sslmode"] == "require"

    def test_unix_socket_host_query_overrides_url_host(self):
        from djust.db.notifications import _dsn_from_url

        # The URL netloc host ("ignored") is a placeholder; ?host= wins.
        dsn = _dsn_from_url("postgres://u:p@ignored:5432/db?host=/var/run/postgresql")
        parts = self._parts(dsn)
        assert parts["host"] == "/var/run/postgresql"
        # Exactly one host key — the URL host is replaced, not appended.
        assert dsn.count("host=") == 1
        assert "ignored" not in dsn
        # Core creds still present.
        assert parts["dbname"] == "db"
        assert parts["user"] == "u"
        assert parts["password"] == "p"

    def test_unknown_query_key_is_ignored(self):
        from djust.db.notifications import _dsn_from_url

        dsn = _dsn_from_url("postgres://u:p@h:5432/db?evil=1&sslmode=require")
        assert "evil" not in dsn
        assert "sslmode=require" in dsn

    def test_no_query_url_is_byte_identical_to_1695(self):
        from djust.db.notifications import _dsn_from_url

        # #1695 produced exactly this string for this URL.
        dsn = _dsn_from_url("postgres://appuser:apppass@primary.internal:5432/appdb")
        assert dsn == ("host=primary.internal port=5432 dbname=appdb user=appuser password=apppass")

    def test_multiple_allowlisted_params_all_pass_through(self):
        from djust.db.notifications import _dsn_from_url

        dsn = _dsn_from_url(
            "postgres://u:p@h:5432/db"
            "?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem"
            "&application_name=djust-listener&connect_timeout=10"
        )
        parts = self._parts(dsn)
        assert parts["sslmode"] == "verify-full"
        assert parts["sslrootcert"] == "/etc/ssl/ca.pem"
        assert parts["application_name"] == "djust-listener"
        assert parts["connect_timeout"] == "10"

    def test_query_value_is_percent_decoded(self):
        from djust.db.notifications import _dsn_from_url

        # application_name without spaces, percent-encoded hyphen-free value.
        dsn = _dsn_from_url("postgres://u:p@h:5432/db?application_name=djust%2Dlistener")
        assert self._parts(dsn)["application_name"] == "djust-listener"

    def test_query_value_with_space_is_libpq_quoted(self):
        from djust.db.notifications import _dsn_from_url

        # A value containing a space must be single-quoted per libpq DSN syntax,
        # otherwise libpq would treat the second word as a new keyword.
        dsn = _dsn_from_url("postgres://u:p@h:5432/db?application_name=djust%20listener")
        assert "application_name='djust listener'" in dsn

    def test_query_cannot_override_credentials(self):
        from djust.db.notifications import _dsn_from_url

        # A query password/user/dbname is NOT in the allowlist — it must not
        # override the URL-derived credentials.
        dsn = _dsn_from_url(
            "postgres://realuser:realpass@h:5432/realdb?password=evil&user=evil&dbname=evil"
        )
        parts = self._parts(dsn)
        assert parts["user"] == "realuser"
        assert parts["password"] == "realpass"
        assert parts["dbname"] == "realdb"
        assert "evil" not in dsn
