"""Consolidated real-time, streaming, and coordination base for ``LiveView`` (#4530).

Composes ``StreamsMixin``, ``StreamingMixin``, ``ServerPushMixin``,
``WaiterMixin``, and ``ActivityMixin`` into a single ``LiveView`` MRO slot
while keeping each standalone mixin importable and subclassable on its own.
"""

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from ..streaming import StreamingMixin
from .activity import ActivityMixin
from .server_push import ServerPushMixin
from .streams import StreamsMixin
from .waiters import WaiterMixin, _Waiter
from ._compose import compose_mixins

if TYPE_CHECKING:

    class ViewRealtimeMixin(
        StreamsMixin,
        StreamingMixin,
        ServerPushMixin,
        WaiterMixin,
        ActivityMixin,
    ):
        """Static typing view of the composed real-time capabilities."""

else:

    class ViewRealtimeMixin:
        """Consolidated streams, streaming, push, waiter, and activity base for ``LiveView``."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            # Initialised by StreamingMixin.__init__
            self._ws_consumer: Any = None
            self._stream_batch: Dict[str, List[dict]] = {}
            self._last_stream_time: float = 0.0
            self._stream_flush_task: Optional[asyncio.Task[Any]] = None
            self._stream_flush_sending: bool = False
            # Initialised by WaiterMixin.__init__
            self._waiters: Dict[str, List[_Waiter]] = {}

    compose_mixins(
        ViewRealtimeMixin,
        (
            StreamsMixin,
            StreamingMixin,
            ServerPushMixin,
            WaiterMixin,
            ActivityMixin,
        ),
    )


__all__ = ["ViewRealtimeMixin"]
