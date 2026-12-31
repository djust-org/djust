"""
``NotificationMixin`` — hooks ``self.listen(channel)`` + ``handle_info(message)``
into any LiveView. Wired up on the WebSocket side by ``LiveViewConsumer``,
which calls ``group_add(f"djust_db_notify_{channel}", self.channel_name)``
for every channel the view subscribed to during ``mount()``.
"""

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, Set

from asgiref.sync import async_to_sync

from ..db.decorators import _validate_channel
from ..db.exceptions import DatabaseNotificationNotSupported

logger = logging.getLogger(__name__)

#: Held until done: an event loop keeps only a weak reference to a task.
_STARTING: "Set[asyncio.Task[None]]" = set()


class NotificationMixin:
    """Subscribe a LiveView to PostgreSQL ``pg_notify`` channels.

    Typical usage::

        from djust import LiveView
        from djust.db import notify_on_save

        @notify_on_save(channel="orders")
        class Order(models.Model):
            ...

        class OrderDashboard(LiveView):
            def mount(self, request, **kwargs):
                self.orders = list(Order.objects.filter(status="pending"))
                self.listen("orders")

            def handle_info(self, message):
                if message["type"] == "db_notify":
                    self.orders = list(Order.objects.filter(status="pending"))
    """

    # Populated lazily on first call to self.listen().
    # Mypy / IDE friendliness:
    _listen_channels: Set[str]

    def listen(self, channel: str) -> None:
        """Subscribe this view to pg_notify on ``channel``.

        Call from ``mount()`` (or any later event handler). Safe to call
        multiple times with the same channel — subsequent calls are no-ops.

        From an ``async def`` handler the listener starts in the background, so a
        failure to start is logged instead of raised.

        Raises:
            ValueError: if the channel name doesn't match the safe
                pattern (``^[a-z_][a-z0-9_]{0,62}$``).
            DatabaseNotificationNotSupported: if psycopg isn't installed
                or the backend isn't postgresql.
        """
        _validate_channel(channel)

        channels = getattr(self, "_listen_channels", None)
        if channels is None:
            channels = set()
            self._listen_channels = channels

        unstarted: Set[str] = self.__dict__.setdefault("_listen_unstarted", set())
        if channel in channels and channel not in unstarted:
            return
        channels.add(channel)

        # Lazily kick the process-wide listener so NOTIFYs start flowing
        # even before the WS consumer wires up the group. The consumer
        # still handles group_add separately when it detects this view.
        try:
            from ..db.notifications import PostgresNotifyListener

            listening = PostgresNotifyListener.instance().ensure_listening
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                async_to_sync(listening)(channel)
                unstarted.discard(channel)
            else:
                # An ``async def`` handler: this thread runs the event loop, so
                # nothing here can wait for the listener.
                unstarted.discard(channel)
                task = loop.create_task(self._start_listening(listening, channel))
                _STARTING.add(task)
                task.add_done_callback(_STARTING.discard)
        except DatabaseNotificationNotSupported:
            # Re-raise so callers know to guard with a feature flag or
            # skip listen() on non-postgres test environments.
            raise
        except Exception as exc:  # noqa: BLE001
            unstarted.add(channel)  # so a later listen() tries again
            logger.warning("listen(%s): failed to start pg listener — %s", channel, exc)

    async def _start_listening(
        self, listening: Callable[[str], Awaitable[None]], channel: str
    ) -> None:
        """Start LISTEN for an ``async def`` caller of :meth:`listen`, which can't wait."""
        try:
            await listening(channel)
        except Exception as exc:  # noqa: BLE001 - no caller is left to raise to
            from djust._internal.exposure.diagnostics import log_failure_for

            self.__dict__.setdefault("_listen_unstarted", set()).add(channel)
            log_failure_for(
                logger,
                (self,),
                exc,
                "listen(%s): failed to start pg listener — %s",
                channel,
                exc,
                level="warning",
            )

    def handle_info(self, message: Dict[str, Any]) -> None:
        """Receive out-of-band messages (e.g. pg_notify events).

        Default implementation is a no-op. Override to react to database
        change notifications::

            def handle_info(self, message):
                if message["type"] == "db_notify":
                    self.refresh()
        """
        # Intentional no-op. Public hook for subclasses.

    def _listen_channels_set(self) -> Iterable[str]:
        """Internal accessor used by the WS consumer. Always returns a set."""
        return getattr(self, "_listen_channels", set())
