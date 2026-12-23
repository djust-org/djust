"""
Dropdown Component Demo

DropdownComponent with links, and with items that call event handlers.
"""

from djust import LiveView
from djust.decorators import event_handler
from djust.components.ui import (
    AlertComponent,
    DropdownComponent,
)
from djust import state


class DropdownDemo(LiveView):
    """
    Demo page for DropdownComponent.
    """

    exposure_policy = "explicit"
    last_action = state("No action yet")
    action_count = state(0, persist="server")
    basic_dropdown = state()
    split_dropdown = state()
    dropdown_variants = state()
    size_small = state()
    size_medium = state()
    size_large = state()
    direction_down = state()
    direction_up = state()
    direction_start = state()
    direction_end = state()
    disabled_dropdown = state()
    actions_dropdown = state()
    status_alert = state()
    template_name = 'demos/dropdown_demo.html'

    def mount(self, request, **kwargs):
        """Initialize dropdown demo"""

        # State for tracking actions
        self.last_action = "No action yet"
        self.action_count = 0

        # ===== DROPDOWNS OF LINKS =====

        # Basic dropdown
        self.basic_dropdown = DropdownComponent(
            label="Basic Menu",
            items=[
                {'text': 'Action', 'url': '#action'},
                {'text': 'Another action', 'url': '#another'},
                {'text': 'Something else', 'url': '#something'},
                {'divider': True},
                {'text': 'Separated link', 'url': '#separated'},
            ],
            variant="primary"
        )

        # Split button dropdown
        self.split_dropdown = DropdownComponent(
            label="Split Button",
            items=[
                {'text': 'Edit', 'url': '#edit'},
                {'text': 'Delete', 'url': '#delete'},
                {'text': 'Archive', 'url': '#archive'},
            ],
            variant="success",
            split=True
        )

        # All variants
        self.dropdown_variants = [
            DropdownComponent(label="Primary", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="primary", size="sm"),

            DropdownComponent(label="Secondary", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="secondary", size="sm"),

            DropdownComponent(label="Success", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="success", size="sm"),

            DropdownComponent(label="Danger", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="danger", size="sm"),

            DropdownComponent(label="Warning", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="warning", size="sm"),

            DropdownComponent(label="Info", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="info", size="sm"),

            DropdownComponent(label="Light", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="light", size="sm"),

            DropdownComponent(label="Dark", items=[
                {'text': 'Item 1', 'url': '#1'},
                {'text': 'Item 2', 'url': '#2'},
            ], variant="dark", size="sm"),
        ]

        # Different sizes
        self.size_small = DropdownComponent(label="Small", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], size="sm")

        self.size_medium = DropdownComponent(label="Medium", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], size="md")

        self.size_large = DropdownComponent(label="Large", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], size="lg")

        # Different directions
        self.direction_down = DropdownComponent(label="Down", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], direction="down")

        self.direction_up = DropdownComponent(label="Up", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], direction="up")

        self.direction_start = DropdownComponent(label="Start", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], direction="start")

        self.direction_end = DropdownComponent(label="End", items=[
            {'text': 'Item 1', 'url': '#1'},
            {'text': 'Item 2', 'url': '#2'},
        ], direction="end")

        # Disabled items
        self.disabled_dropdown = DropdownComponent(
            label="Menu with Disabled",
            items=[
                {'text': 'Active item', 'url': '#active'},
                {'text': 'Disabled item', 'url': '#disabled', 'disabled': True},
                {'divider': True},
                {'text': 'Another active', 'url': '#active2'},
                {'text': 'Another disabled', 'url': '#disabled2', 'disabled': True},
            ],
            variant="secondary"
        )

        # ===== DROPDOWN WITH EVENT HANDLERS =====

        # Interactive dropdown with event handlers
        self.actions_dropdown = DropdownComponent(
            label="Actions",
            variant="primary",
            items=[
                {'text': 'Edit', 'action': 'handle_edit', 'icon': '✏️'},
                {'text': 'Duplicate', 'action': 'handle_duplicate', 'icon': '📋'},
                {'text': 'Share', 'action': 'handle_share', 'icon': '🔗'},
                {'divider': True},
                {'text': 'Delete', 'action': 'handle_delete', 'icon': '🗑️', 'variant': 'danger'},
            ]
        )

        # Shows the last action
        self.status_alert = AlertComponent(message=self.last_action, type="info")

    @event_handler
    def handle_edit(self):
        """Handle edit action"""
        self.action_count += 1
        self.last_action = f"Edit clicked! (Action #{self.action_count})"
        self.status_alert = AlertComponent(message=self.last_action, type="info")

    @event_handler
    def handle_duplicate(self):
        """Handle duplicate action"""
        self.action_count += 1
        self.last_action = f"Duplicate clicked! (Action #{self.action_count})"
        self.status_alert = AlertComponent(message=self.last_action, type="success")

    @event_handler
    def handle_share(self):
        """Handle share action"""
        self.action_count += 1
        self.last_action = f"Share clicked! (Action #{self.action_count})"
        self.status_alert = AlertComponent(message=self.last_action, type="info")

    @event_handler
    def handle_delete(self):
        """Handle delete action"""
        self.action_count += 1
        self.last_action = f"Delete clicked! (Action #{self.action_count})"
        self.status_alert = AlertComponent(message=self.last_action, type="danger")

    def get_context_data(self, **kwargs):
        """Pass dropdown components to template"""
        context = super().get_context_data(**kwargs)
        context.update({
            'basic_dropdown': self.basic_dropdown,
            'split_dropdown': self.split_dropdown,
            'dropdown_variants': self.dropdown_variants,
            'size_small': self.size_small,
            'size_medium': self.size_medium,
            'size_large': self.size_large,
            'direction_down': self.direction_down,
            'direction_up': self.direction_up,
            'direction_start': self.direction_start,
            'direction_end': self.direction_end,
            'disabled_dropdown': self.disabled_dropdown,
            'actions_dropdown': self.actions_dropdown,
            'status_alert': self.status_alert,
            'last_action': self.last_action,
            'action_count': self.action_count,
        })
        return context
