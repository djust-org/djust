"""Consolidated outbound-effect and client-command capability base for ``LiveView`` (#4530).

Composes ``PushEventMixin``, ``NavigationMixin``, ``FlashMixin``,
``PageMetadataMixin``, ``LayoutMixin``, and ``NotificationMixin`` on top of
:class:`~djust.mixins.commands.CommandsMixin` so ``LiveView`` exposes the
complete browser-effect API through a single MRO slot while preserving
``isinstance(view, CommandsMixin)`` and standalone mixin compatibility.
"""

from typing import TYPE_CHECKING, Any, Dict

from .commands import CommandsMixin
from .flash import FlashMixin
from .layout import LayoutMixin
from .navigation import NavigationMixin
from .notifications import NotificationMixin
from .page_metadata import PageMetadataMixin
from .push_events import PushEventMixin
from ._compose import compose_mixins

if TYPE_CHECKING:

    class ViewEffectsMixin(
        PushEventMixin,
        NavigationMixin,
        FlashMixin,
        PageMetadataMixin,
        LayoutMixin,
        NotificationMixin,
    ):
        """Static typing view of the composed browser-effect capabilities."""

else:

    class ViewEffectsMixin(CommandsMixin):
        """Consolidated browser-effect and client-command base for ``LiveView``."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            # Initialised by PageMetadataMixin.__init__
            self._page_title: str = ""
            self._page_meta: Dict[str, str] = {}

    compose_mixins(
        ViewEffectsMixin,
        (
            PushEventMixin,
            NavigationMixin,
            FlashMixin,
            PageMetadataMixin,
            LayoutMixin,
            NotificationMixin,
        ),
    )


__all__ = ["ViewEffectsMixin"]
