"""
Tabs component for djust.

Provides tabbed navigation with multiple panels.
"""

from djust.components._alias_deprecation import warn_alias
from typing import Dict, Any
from dataclasses import dataclass
from django.utils.html import conditional_escape
from djust.components.utils import attr_text
from django.utils.safestring import SafeString
from ..base import LiveComponent
from ...decorators import event_handler


@dataclass
class TabItem:
    """
    Represents a single tab with its content.

    Args:
        id: Unique identifier for the tab
        label: Display label for the tab button
        content: HTML content to show when tab is active
        badge: Optional badge text (e.g., notification count)
        disabled: Whether the tab is disabled
    """

    id: str
    label: str
    content: str = ""
    badge: str = ""
    disabled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary format for backward compatibility"""
        result: Dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "content": self.content,
        }
        if self.badge:
            result["badge"] = self.badge
        if self.disabled:
            result["disabled"] = self.disabled
        return result


class TabsComponent(LiveComponent):
    """
    Tabbed interface component.

    Displays content in switchable tabs with reactive state management.

    Usage:
        from djust.components import TabsComponent

        # In your LiveView:
        def mount(self, request):
            self.profile_tabs = TabsComponent(
                tabs=[
                    {'id': 'profile', 'label': 'Profile', 'content': 'Profile information...'},
                    {'id': 'settings', 'label': 'Settings', 'content': 'Settings panel...'},
                    {'id': 'security', 'label': 'Security', 'content': 'Security options...', 'badge': '2'},
                ],
                active='profile'
            )

        # In template:
        {{ profile_tabs.render }}

        # Methods:
        def switch_to_settings(self):
            self.profile_tabs.activate_tab('settings')
    """

    template_name = None  # Uses inline rendering

    def mount(self, **kwargs: Any) -> None:
        """Initialize tabs state"""
        self.active = kwargs.get("active", None)
        self.variant = kwargs.get("variant", "tabs")  # tabs, pills
        self.vertical = kwargs.get("vertical", False)
        self.action = kwargs.get("action", "activate_tab")  # Custom action name

        # Dicts are deprecated to 3.0 (#4207): pass TabItem objects
        tabs = kwargs.get("tabs", [])
        self.tabs = []
        for tab in tabs:
            if isinstance(tab, TabItem):
                self.tabs.append(tab.to_dict())
            else:
                warn_alias("Tabs", "dict tabs", "TabItem objects")
                self.tabs.append(tab)

        # Set first tab as active if none specified
        if not self.active and self.tabs:
            self.active = self.tabs[0]["id"]

    def get_context_data(self) -> Dict[str, Any]:
        """Get tabs context"""
        return {
            "tabs": self.tabs,
            "active": self.active,
            "variant": self.variant,
            "vertical": self.vertical,
        }

    def _tab_attr(self, tab_id: str) -> str:
        """``dj-click`` for a tab button. The default ``activate_tab`` is THIS
        component's handler and carries ``data-component-id`` so the click
        routes here (#2776); a parent-supplied ``action`` stays routed to the
        parent view (mirrors ``BadgeComponent._dismiss_attr``, #2756)."""
        attrs = f'dj-click="{conditional_escape(self.action)}"'
        if self.action == "activate_tab":
            attrs += f' data-component-id="{conditional_escape(self.component_id)}"'
        return f'{attrs} dj-value-tab="{attr_text(tab_id)}"'

    @event_handler()
    def activate_tab(self, tab: str = "", **kwargs: Any) -> None:
        """Switch to a different tab.

        Decorated because only @event_handler methods are client events (#2776); the
        parameter is ``tab`` because the button sends ``dj-value-tab``.
        """
        self.active = tab
        self.trigger_update()

    def render(self) -> SafeString:
        """Render tabs with inline HTML"""
        from django.utils.safestring import mark_safe
        from ...config import config

        framework = config.get("css_framework", "bootstrap5")

        if framework == "bootstrap5":
            return mark_safe(self._render_bootstrap())
        elif framework == "tailwind":
            return mark_safe(self._render_tailwind())
        else:
            return mark_safe(self._render_plain())

    def _render_bootstrap(self) -> str:
        """Render Bootstrap 5 tabs"""
        nav_class = "nav-pills" if self.variant == "pills" else "nav-tabs"
        flex_class = " flex-column" if self.vertical else ""

        html = f'<div id="{attr_text(self.component_id)}">'

        # Nav tabs
        html += f'<ul class="nav {nav_class}{flex_class}" role="tablist">'

        for tab in self.tabs:
            tab_id = tab["id"]
            label = tab["label"]
            badge = tab.get("badge", "")
            disabled = tab.get("disabled", False)

            active_class = " active" if str(tab_id) == str(self.active) else ""
            disabled_class = " disabled" if disabled else ""

            badge_html = (
                f' <span class="badge bg-secondary">{conditional_escape(badge)}</span>'
                if badge
                else ""
            )

            html += f"""<li class="nav-item" role="presentation">
                <button class="nav-link{active_class}{disabled_class}" {self._tab_attr(tab_id)}
                        type="button" role="tab">{conditional_escape(label)}{badge_html}</button>
            </li>"""

        html += "</ul>"

        # Tab content
        html += '<div class="tab-content mt-3">'

        for tab in self.tabs:
            tab_id = tab["id"]
            content = tab.get("content", "")
            active_class = " show active" if str(tab_id) == str(self.active) else ""

            html += f'<div class="tab-pane fade{active_class}" id="tab-{attr_text(tab_id)}">{conditional_escape(content)}</div>'

        html += "</div></div>"
        return html

    def _render_tailwind(self) -> str:
        """Render Tailwind CSS tabs"""
        html = f'<div id="{attr_text(self.component_id)}">'

        # Nav tabs
        border_class = (
            "border-b border-gray-200" if not self.vertical else "border-r border-gray-200"
        )
        flex_class = "flex space-x-8" if not self.vertical else "flex flex-col space-y-2"

        html += f'<div class="{border_class}">'
        html += f'<nav class="{flex_class}" aria-label="Tabs">'

        for tab in self.tabs:
            tab_id = tab["id"]
            label = tab["label"]
            badge = tab.get("badge", "")
            disabled = tab.get("disabled", False)

            if str(tab_id) == str(self.active):
                if self.variant == "pills":
                    classes = "bg-blue-100 text-blue-700"
                else:
                    classes = "border-blue-500 text-blue-600"
            else:
                if self.variant == "pills":
                    classes = "text-gray-500 hover:text-gray-700"
                else:
                    classes = (
                        "border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300"
                    )

            if disabled:
                classes += " opacity-50 cursor-not-allowed"

            if self.variant == "pills":
                base_classes = "px-3 py-2 font-medium text-sm rounded-md"
            else:
                base_classes = "border-b-2 py-4 px-1 text-sm font-medium"

            badge_html = (
                f' <span class="ml-2 bg-gray-100 text-gray-900 py-0.5 px-2.5 rounded-full text-xs">{conditional_escape(badge)}</span>'
                if badge
                else ""
            )

            click_attr = f" {self._tab_attr(tab_id)}" if not disabled else ""

            html += f'<button class="{base_classes} {classes}"{click_attr}>{conditional_escape(label)}{badge_html}</button>'

        html += "</nav></div>"

        # Tab content
        html += '<div class="mt-4">'

        for tab in self.tabs:
            tab_id = tab["id"]
            content = tab.get("content", "")
            display = "" if str(tab_id) == str(self.active) else " hidden"

            html += f'<div id="tab-{attr_text(tab_id)}" class="tab-pane{display}">{conditional_escape(content)}</div>'

        html += "</div></div>"
        return html

    def _render_plain(self) -> str:
        """Render plain HTML tabs"""
        html = f'<div class="tabs" id="{attr_text(self.component_id)}">'

        # Nav tabs
        html += '<div class="tabs-nav">'

        for tab in self.tabs:
            tab_id = tab["id"]
            label = tab["label"]
            badge = tab.get("badge", "")
            disabled = tab.get("disabled", False)

            active_class = " active" if str(tab_id) == str(self.active) else ""
            disabled_class = " disabled" if disabled else ""

            badge_html = f' <span class="badge">{conditional_escape(badge)}</span>' if badge else ""

            html += f'<button class="tab{active_class}{disabled_class}" {self._tab_attr(tab_id)}>{conditional_escape(label)}{badge_html}</button>'

        html += "</div>"

        # Tab content
        html += '<div class="tabs-content">'

        for tab in self.tabs:
            tab_id = tab["id"]
            content = tab.get("content", "")
            # An inactive pane is `hidden`, not an inline style a strict CSP refuses (#4139).
            display = "" if str(tab_id) == str(self.active) else " hidden"

            html += f'<div class="tab-pane" id="tab-{attr_text(tab_id)}"{display}>{conditional_escape(content)}</div>'

        html += "</div></div>"
        return html
