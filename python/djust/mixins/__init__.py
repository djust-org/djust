"""
LiveView mixins - logical groupings of LiveView functionality.

Each mixin handles a specific concern and is composed into the LiveView class
via multiple inheritance.
"""

from .streams import StreamsMixin
from .template import TemplateMixin
from .components import ComponentMixin
from .jit import JITMixin
from .context import ContextMixin
from .rust_bridge import RustBridgeMixin
from .handlers import HandlerMixin
from .request import RequestMixin
from .post_processing import PostProcessingMixin
from .model_binding import ModelBindingMixin
from .commands import CommandsMixin
from .push_events import PushEventMixin
from .navigation import NavigationMixin
from .async_work import AsyncWorkMixin
from .server_push import ServerPushMixin
from .flash import FlashMixin
from .page_metadata import PageMetadataMixin
from .layout import LayoutMixin
from .waiters import WaiterMixin
from .notifications import NotificationMixin
from .sticky import StickyChildRegistry
from .activity import ActivityMixin
from ..streaming import StreamingMixin
from .composition import ViewCompositionMixin
from .effects import ViewEffectsMixin
from .realtime import ViewRealtimeMixin

__all__ = [
    "StreamsMixin",
    "TemplateMixin",
    "ComponentMixin",
    "JITMixin",
    "ContextMixin",
    "RustBridgeMixin",
    "HandlerMixin",
    "RequestMixin",
    "ModelBindingMixin",
    "CommandsMixin",
    "PushEventMixin",
    "NavigationMixin",
    "PostProcessingMixin",
    "StreamingMixin",
    "AsyncWorkMixin",
    "ServerPushMixin",
    "FlashMixin",
    "PageMetadataMixin",
    "LayoutMixin",
    "WaiterMixin",
    "NotificationMixin",
    "StickyChildRegistry",
    "ActivityMixin",
    "ViewCompositionMixin",
    "ViewEffectsMixin",
    "ViewRealtimeMixin",
]
