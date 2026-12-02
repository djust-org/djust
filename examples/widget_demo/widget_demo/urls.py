"""Route the demo and serve its collected static files on loopback."""

from django.conf import settings
from django.urls import path
from django.views.static import serve

from .views import BareView, TicketHandoffView, WidgetDemoView

urlpatterns = [
    path("", WidgetDemoView.as_view(), name="editors"),
    path("tutorial/", TicketHandoffView.as_view(), name="tutorial"),
    path("bare/", BareView.as_view(), name="bare"),
    path("late/", WidgetDemoView.as_view(), {"start_empty": True}, name="late"),
    # Serve STATIC_ROOT directly so manifest names work in this local demo.
    path("static/<path:path>", serve, {"document_root": settings.STATIC_ROOT}),
]
