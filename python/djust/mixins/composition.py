"""Consolidated view-composition, binding, and post-processing base for ``LiveView`` (#4530).

Composes ``ContextProviderMixin``, ``ComponentMixin``, ``HandlerMixin``,
``PostProcessingMixin``, ``ModelBindingMixin``, and ``StickyChildRegistry``
into a single ``LiveView`` MRO slot while keeping every source mixin class
available for standalone import and subclassing.
"""

from typing import TYPE_CHECKING

from .._context_provider import ContextProviderMixin
from .components import ComponentMixin
from .handlers import HandlerMixin
from .model_binding import ModelBindingMixin
from .post_processing import PostProcessingMixin
from .sticky import StickyChildRegistry
from ._compose import compose_mixins

if TYPE_CHECKING:

    class ViewCompositionMixin(
        ContextProviderMixin,
        ComponentMixin,
        HandlerMixin,
        PostProcessingMixin,
        ModelBindingMixin,
        StickyChildRegistry,
    ):
        """Static typing view of the composed view-composition capabilities."""

else:

    class ViewCompositionMixin:
        """Consolidated composition, handler, binding, and sticky-child base for ``LiveView``."""

    compose_mixins(
        ViewCompositionMixin,
        (
            ContextProviderMixin,
            ComponentMixin,
            HandlerMixin,
            PostProcessingMixin,
            ModelBindingMixin,
            StickyChildRegistry,
        ),
    )


__all__ = ["ViewCompositionMixin"]
