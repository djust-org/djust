"""
Component Showcase - 29 djust components in one interactive page.
"""

from django.utils.html import format_html

from djust import LiveView
from djust.decorators import event_handler
from djust.components.components import (
    # Display
    Alert, Avatar, Badge, Button, Card, Icon, Progress, Spinner, Toast, Tooltip,
    # Forms
    Switch,
    # Containers
    Accordion, Modal, Tabs,
    # Navigation
    Breadcrumb, Dropdown, Pagination,
)
from djust.components.ui import (
    ButtonGroup, Checkbox, Divider, Input, ListGroup, NavBar, Offcanvas, Radio, Range,
    Select, Table, TextArea,
)
from djust import state


class ComponentShowcaseView(LiveView):
    """Interactive showcase of all djust components."""

    exposure_policy = "explicit"
    counter = state(0, persist="server")
    switch_enabled = state(True, persist="server")
    page = state(5, persist="server")
    open_section = state("section-1", persist="server")
    menu_open = state(False, persist="server")
    slider_value = state(50)
    selected_radio = state("medium")
    alert_success = state()
    alert_warning = state()
    alert_danger = state()
    avatar_image = state()
    avatar_initials = state()
    badge_primary = state()
    badge_success = state()
    badge_danger = state()
    button_primary = state()
    button_outline = state()
    button_lg = state()
    card_simple = state()
    spinner_border = state()
    spinner_grow = state()
    progress_75 = state()
    progress_animated = state()
    tooltip_example = state()
    toast_success = state()
    divider_simple = state()
    divider_text = state()
    icon_star = state()
    icon_check = state()
    input_text = state()
    input_email = state()
    select_country = state()
    checkbox_terms = state()
    checkbox_newsletter = state()
    textarea_bio = state()
    radio_size = state()
    switch_notifications = state()
    range_volume = state()
    modal_example = state()
    tabs_example = state()
    accordion_example = state()
    offcanvas_example = state()
    breadcrumb_example = state()
    pagination_example = state()
    dropdown_example = state()
    navbar_example = state()
    button_group_example = state()
    list_group_example = state()
    table_example = state()
    template_name = 'demos/component_showcase.html'

    def mount(self, request):
        """Initialize all components for the showcase."""
        # Current active category (for filtering)
        self.active_category = request.GET.get('category', 'all')

        # Search query
        self.search_query = ""

        # Interactive states (must be set before initializing components)
        # Only initialize if not already set (i.e., not restored from session in HTTP mode)
        if not hasattr(self, 'counter'):
            self.counter = 0
        if not hasattr(self, 'switch_enabled'):
            self.switch_enabled = True
        if not hasattr(self, 'slider_value'):
            self.slider_value = 50
        if not hasattr(self, 'selected_radio'):
            self.selected_radio = "medium"

        # Initialize all components
        self._init_display_components()
        self._init_form_components()
        self._init_container_components()
        self._init_navigation_components()
        self._init_layout_components()
        self._init_data_components()

    def _init_display_components(self):
        """Initialize display components."""
        self.alert_success = Alert("Operation successful!", variant="success", dismissible=True)
        self.alert_warning = Alert("Warning: Please review your input", variant="warning")
        self.alert_danger = Alert("Error: Something went wrong", variant="danger")

        self.avatar_image = Avatar(
            src="https://ui-avatars.com/api/?name=John+Doe&size=128",
            alt="John Doe",
            size="lg",
            status="online"
        )
        self.avatar_initials = Avatar(initials="JD", size="md")

        self.badge_primary = Badge("New")
        self.badge_success = Badge("Success", variant="success")
        self.badge_danger = Badge("5", variant="danger")

        self.button_primary = Button("Primary", variant="primary")
        self.button_outline = Button("Ghost", variant="ghost")
        self.button_lg = Button("Large", variant="success", size="lg")

        self.card_simple = Card(
            header="Simple Card",
            content="This is a basic card component with header and body content.",
            footer="Card Footer"
        )

        self.spinner_border = Spinner(variant="primary", size="md")
        self.spinner_grow = Spinner(variant="muted", size="sm")

        self.progress_75 = Progress(value=75, variant="success", show_value=True)
        self.progress_animated = Progress(
            value=40,
            variant="info",
            show_value=True
        )

        self.tooltip_example = Tooltip("This is a helpful tooltip!", content="Hover me")

        self.toast_success = Toast.success("Your changes have been saved!", duration=0)

        self.divider_simple = Divider()
        self.divider_text = Divider(text="OR", margin="lg")

        self.icon_star = Icon("star", size="lg")
        self.icon_check = Icon("check-circle")

    def _init_form_components(self):
        """Initialize form components."""
        self.input_text = Input(
            name="username",
            label="Username",
            placeholder="Enter your username",
            required=True
        )

        self.input_email = Input(
            name="email",
            label="Email Address",
            type="email",
            placeholder="you@example.com",
            help_text="We'll never share your email"
        )

        self.select_country = Select(
            name="country",
            label="Country",
            options=[
                {'value': 'us', 'label': 'United States'},
                {'value': 'uk', 'label': 'United Kingdom'},
                {'value': 'ca', 'label': 'Canada'},
            ],
            value="us"
        )

        self.checkbox_terms = Checkbox(
            name="terms",
            label="I agree to the terms and conditions"
        )

        self.checkbox_newsletter = Checkbox(
            name="newsletter",
            label="Subscribe to newsletter",
            checked=True
        )

        self.textarea_bio = TextArea(
            name="bio",
            label="Biography",
            placeholder="Tell us about yourself...",
            rows=4
        )

        self.radio_size = Radio(
            name="size",
            label="Select Size",
            options=[
                {'value': 'small', 'label': 'Small'},
                {'value': 'medium', 'label': 'Medium'},
                {'value': 'large', 'label': 'Large'},
            ],
            value=self.selected_radio
        )

        self.switch_notifications = Switch(
            name="notifications",
            label="Enable notifications",
            checked=self.switch_enabled
        )

        self.range_volume = Range(
            name="volume",
            label="Volume",
            value=self.slider_value,
            min_value=0,
            max_value=100,
            show_value=True
        )

    def _init_container_components(self):
        """Initialize container components."""
        self._show_modal(False)
        self._show_tab("home")
        self._show_section()

        self.offcanvas_example = Offcanvas(
            title="Offcanvas Menu",
            body="<p>This is the offcanvas content.</p>",
            id="offcanvasExample",
            placement="start"
        )

    def _show_modal(self, is_open):
        self.modal_example = Modal(
            title="Confirm Action",
            content="Are you sure you want to continue?",
            is_open=is_open,
        )

    def _show_tab(self, tab):
        contents = {
            "home": "Welcome to the home tab!",
            "profile": "Your profile information.",
            "contact": "Contact us here.",
        }
        self.tabs_example = Tabs(
            tabs=[{"id": key, "label": key.title()} for key in contents],
            active=tab,
            content=contents.get(tab, ""),
        )

    def _show_section(self):
        self.accordion_example = Accordion(
            items=[
                {
                    "id": f"section-{n}",
                    "title": f"Section {n}",
                    "content": f"Content for section {n}",
                }
                for n in (1, 2, 3)
            ],
            active=self.open_section,
        )

    def _show_page(self):
        self.pagination_example = Pagination(page=self.page, total_pages=10)

    def _show_dropdown(self):
        self.dropdown_example = Dropdown(
            label="Actions",
            content=format_html(
                '<a href="{}">Edit</a> <a href="{}">Archive</a>', "#edit", "#archive"
            ),
            is_open=self.menu_open,
        )

    def _init_navigation_components(self):
        """Initialize navigation components."""
        self.breadcrumb_example = Breadcrumb(items=[
            {'label': 'Home', 'url': '/'},
            {'label': 'Components', 'url': '/components'},
            {'label': 'Showcase', 'url': None},  # Current page
        ])

        self._show_page()
        self._show_dropdown()

        self.navbar_example = NavBar(
            brand={'text': 'djust', 'url': '/'},
            items=[
                {'label': 'Home', 'url': '/'},
                {'label': 'Demos', 'url': '/demos/'},
                {'label': 'Components', 'url': '/demos/component-showcase/', 'active': True},
                {'label': 'Docs', 'url': '/docs/'},
            ],
            variant="dark"
        )

    def _init_layout_components(self):
        """Initialize layout components."""
        self.button_group_example = ButtonGroup(
            buttons=[
                {'label': 'Left', 'variant': 'outline-primary'},
                {'label': 'Middle', 'variant': 'outline-primary', 'active': True},
                {'label': 'Right', 'variant': 'outline-primary'},
            ]
        )

        self.list_group_example = ListGroup(items=[
            {'label': 'Dashboard', 'url': '#dashboard', 'active': True},
            {'label': 'Profile', 'url': '#profile'},
            {'label': 'Settings', 'url': '#settings'},
        ])

    def _init_data_components(self):
        """Initialize data components."""
        self.table_example = Table(
            columns=[
                {'key': 'name', 'label': 'Name'},
                {'key': 'email', 'label': 'Email'},
                {'key': 'status', 'label': 'Status'},
            ],
            data=[
                {'name': 'John Doe', 'email': 'john@example.com', 'status': 'Active'},
                {'name': 'Jane Smith', 'email': 'jane@example.com', 'status': 'Active'},
                {'name': 'Bob Wilson', 'email': 'bob@example.com', 'status': 'Inactive'},
            ],
            striped=True,
            hover=True
        )

    @event_handler
    def increment(self):
        """Increment the counter (for interactive demo)."""
        self.counter += 1

    @event_handler
    def decrement(self):
        """Decrement the counter."""
        self.counter -= 1

    @event_handler
    def toggle_switch(self):
        """Toggle the switch state.

        ``switch_enabled`` is the declared state; the component is set from it.
        """
        self.switch_enabled = not self.switch_enabled
        # Rebuilt from the declared state rather than updated in place: the
        # component is not persisted, so on the HTTP fallback the one mount()
        # built does not know the restored value.
        self.switch_notifications = Switch(
            name="notifications",
            label="Enable notifications",
            checked=self.switch_enabled,
        )

    def update_slider(self, value: str = "50", **kwargs):
        """Update slider value."""
        self.slider_value = float(value)
        # Update component in-place
        self.range_volume.update(value=self.slider_value)

    def update_radio(self, size: str = "medium", **kwargs):
        """Update radio selection."""
        self.selected_radio = size
        # Update component in-place
        self.radio_size.update(value=self.selected_radio)

    def search_components(self, query: str = "", **kwargs):
        """Filter components by search query."""
        self.search_query = query.lower()

    def filter_category(self, category: str = "all", **kwargs):
        """Filter components by category."""
        self.active_category = category

    @event_handler
    def open_modal(self):
        self._show_modal(True)

    @event_handler
    def close_modal(self):
        self._show_modal(False)

    @event_handler
    def set_tab(self, value: str = "home", **kwargs):
        self._show_tab(value)

    @event_handler
    def accordion_toggle(self, value: str = "", **kwargs):
        self.open_section = "" if self.open_section == value else value
        self._show_section()

    @event_handler
    def page_prev(self):
        self.page = max(self.page - 1, 1)
        self._show_page()

    @event_handler
    def page_next(self):
        self.page = min(self.page + 1, 10)
        self._show_page()

    @event_handler
    def toggle_dropdown(self):
        self.menu_open = not self.menu_open
        self._show_dropdown()

    def get_context_data(self, **kwargs):
        """Return context data for template."""
        return {
            # Categories
            'active_category': self.active_category,
            'search_query': self.search_query,

            # Display Components
            'alert_success': self.alert_success,
            'alert_warning': self.alert_warning,
            'alert_danger': self.alert_danger,
            'avatar_image': self.avatar_image,
            'avatar_initials': self.avatar_initials,
            'badge_primary': self.badge_primary,
            'badge_success': self.badge_success,
            'badge_danger': self.badge_danger,
            'button_primary': self.button_primary,
            'button_outline': self.button_outline,
            'button_lg': self.button_lg,
            'card_simple': self.card_simple,
            'spinner_border': self.spinner_border,
            'spinner_grow': self.spinner_grow,
            'progress_75': self.progress_75,
            'progress_animated': self.progress_animated,
            'tooltip_example': self.tooltip_example,
            'toast_success': self.toast_success,
            'divider_simple': self.divider_simple,
            'divider_text': self.divider_text,
            'icon_star': self.icon_star,
            'icon_check': self.icon_check,

            # Form Components
            'input_text': self.input_text,
            'input_email': self.input_email,
            'select_country': self.select_country,
            'checkbox_terms': self.checkbox_terms,
            'checkbox_newsletter': self.checkbox_newsletter,
            'textarea_bio': self.textarea_bio,
            'radio_size': self.radio_size,
            'switch_notifications': self.switch_notifications,
            'range_volume': self.range_volume,

            # Container Components
            'modal_example': self.modal_example,
            'tabs_example': self.tabs_example,
            'accordion_example': self.accordion_example,
            'offcanvas_example': self.offcanvas_example,

            # Navigation Components
            'breadcrumb_example': self.breadcrumb_example,
            'pagination_example': self.pagination_example,
            'dropdown_example': self.dropdown_example,
            'navbar_example': self.navbar_example,

            # Layout Components
            'button_group_example': self.button_group_example,
            'list_group_example': self.list_group_example,

            # Data Components
            'table_example': self.table_example,

            # Interactive states
            'counter': self.counter,
            'switch_enabled': self.switch_enabled,
            'slider_value': self.slider_value,
            'selected_radio': self.selected_radio,
        }
