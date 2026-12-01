"""Compare JS Commands and browser-local bindings on the same LiveView."""

from typing import Any

from djust import LiveView, event_handler, state
from djust.js import JSChain


TABS = (("overview", "Overview"), ("details", "Details"))


def _tab_ids(widget: str, name: str, generation: int) -> tuple[str, str]:
    return f"{widget}-{name}-tab", f"{widget}-{name}-panel-{generation}"


def _commands(selected: str, generation: int) -> JSChain:
    chain = JSChain()
    for name, _ in TABS:
        tab_id, panel_id = _tab_ids("commands", name, generation)
        chain = chain.set_attr("aria-selected", str(name == selected).lower(), to=f"#{tab_id}")
        if name == selected:
            chain = chain.remove_attr("hidden", to=f"#{panel_id}")
        else:
            chain = chain.set_attr("hidden", "", to=f"#{panel_id}")
    return chain


def _widget(widget: str, title: str, generation: int) -> dict[str, Any]:
    tabs = []
    bindings = widget == "bindings"
    for name, label in TABS:
        tab_id, panel_id = _tab_ids(widget, name, generation)
        action = None if bindings else _commands(name, generation)
        tabs.append(
            {
                "name": name,
                "label": label,
                "tab_id": tab_id,
                "panel_id": panel_id,
                "action": action.to_json() if action else "",
                "operations": len(action.ops) if action else 1,
            }
        )
    return {
        "id": widget,
        "title": title,
        "uses_local_bindings": bindings,
        "tabs": tabs,
        "details": tabs[1],
    }


class LocalTabsDemoView(LiveView):
    """Apply one server update to both independent tab sets."""

    template_name = "demos/local_tabs.html"
    exposure_policy = "explicit"
    login_required = False  # The public demo only renders synthetic content and a counter.
    revision = state(0)
    panel_generation = state(0, render=False)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return {
            **super().get_context_data(**kwargs),
            "widgets": (
                _widget("commands", "JS Commands", self.panel_generation),
                _widget("bindings", "Declarative bindings", self.panel_generation),
            ),
        }

    @event_handler()
    def patch_tabs(self) -> None:
        """Change text in both sets of existing panels."""
        self.revision += 1

    @event_handler()
    def replace_panels(self) -> None:
        """Send fresh panel elements while keeping the tab sets mounted."""
        self.revision += 1
        self.panel_generation += 1
