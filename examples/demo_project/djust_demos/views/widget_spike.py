"""React, Vue, and Svelte versions of the same widget adapter demo."""

from typing import Any

from djust import LiveView, event_handler, state


class WidgetSpikeView(LiveView):
    template_name = "demos/widget_spike.html"
    exposure_policy = "explicit"
    login_required = False  # The demo only handles session-local, synthetic notes.
    framework = "React"
    widget_name = "spike-notes-react"  # DJUST_WIDGETS maps it to demos/widget-spike/bundle.js

    revision = state(0)
    right_open = state(True)
    left_saved = state("")
    right_saved = state("")
    saves = state(0)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return {
            **super().get_context_data(**kwargs),
            "widget_framework": self.framework,
            "widget_name": self.widget_name,
            "left_props": {"label": "Left", "revision": self.revision},
            "right_props": {"label": "Right", "revision": 0},
        }

    @event_handler()
    def bump_left(self) -> None:
        self.revision += 1

    @event_handler()
    def toggle_right(self) -> None:
        self.right_open = not self.right_open

    @event_handler()
    def save_left(self, text: str) -> None:
        if len(text) > 1000:
            return
        self.left_saved = text
        self.saves += 1

    @event_handler()
    def save_right(self, text: str) -> None:
        if len(text) > 1000:
            return
        self.right_saved = text
        self.saves += 1


class VueWidgetSpikeView(WidgetSpikeView):
    framework = "Vue"
    widget_name = "spike-notes-vue"


class SvelteWidgetSpikeView(WidgetSpikeView):
    framework = "Svelte"
    widget_name = "spike-notes-svelte"
