"""LiveViews used to verify widget ownership and transport behavior."""

from typing import Any

from django.http import HttpRequest
from djust import LiveView, event_handler, state


class BareView(LiveView):
    """Exercise a LiveView that never renders a widget."""

    login_required = False
    template_name = "bare.html"
    count = state(0)

    @event_handler()
    def increment(self) -> None:
        """Update the bare LiveView."""
        self.count += 1


class WidgetDemoView(LiveView):
    """Edit two independent notes while the server controls revision and visibility."""

    login_required = False
    template_name = "editors.html"
    left_open = state(True, persist="server")
    right_open = state(True, persist="server")
    left_props = state({"label": "Left", "revision": 0}, persist="server")
    right_props = state({"label": "Right", "revision": 0}, persist="server")
    left_saved = state("", persist="server")
    right_saved = state("", persist="server")
    saves = state(0, persist="server")

    def mount(self, request: HttpRequest, start_empty: bool = False, **kwargs: Any) -> None:
        """Set the initial visibility for this route."""
        self.left_open = not start_empty
        self.right_open = not start_empty

    @event_handler()
    def bump_left(self) -> None:
        """Change the left editor's revision prop."""
        self.left_props = {**self.left_props, "revision": self.left_props["revision"] + 1}

    @event_handler()
    def show_left(self) -> None:
        """Insert the left editor."""
        self.left_open = True

    @event_handler()
    def toggle_right(self) -> None:
        """Remove or restore the right editor."""
        self.right_open = not self.right_open

    @event_handler()
    def save_left(self, text: str) -> None:
        """Accept a draft from the left editor."""
        self.left_saved = text
        self.saves += 1

    @event_handler()
    def save_right(self, text: str) -> None:
        """Accept a draft from the right editor."""
        self.right_saved = text
        self.saves += 1
