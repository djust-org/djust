# Components

djust has two types of components: **stateless** (fast rendering, no events) and **stateful** (LiveComponent, full lifecycle).

## Stateless Components

Use for pure display elements — badges, icons, cards, alerts that don't need to handle events themselves.

```python
from djust.components.base import Component

class StatusDot(Component):
    template = '<span class="dot dot-{{ color }}"></span>'

    def __init__(self, color: str = "green"):
        super().__init__(color=color)
        self.color = color

    def get_context_data(self):
        return {"color": self.color}
```

Use in a LiveView:

```python
class MyView(LiveView):
    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "status_dot": StatusDot(color="green")}
```

Build the component in `get_context_data()`, or keep it on a private attribute
(`self._status_dot`) and hand it over there. A component assigned to a public
attribute (`self.status_dot = StatusDot(...)`) is refused at the first render
with an `ExposureConfigurationError`.

In the template: `{{ status_dot }}` — calls `__str__()` → `render()`, which
marks the markup safe, so no `|safe` is needed on any render path (an earlier
version of this note said otherwise while
[#2501](https://github.com/djust-org/djust/issues/2501) was open; it is
closed).

A component's constructor kwargs are its **state**, and writing an attribute
writes that state
([ADR-033](https://github.com/djust-org/djust/blob/main/docs/adr/033-plain-component-state-and-identity.md)).
So a handler changes the component the way it changes any attribute, and the
re-render carries it:

```python
class MyView(LiveView):
    def mount(self, request, **kwargs):
        self._rating = Rating(value=4, max_stars=5)

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "rating": self._rating}

    @event_handler()
    def set_rating(self, value: int):
        self._rating.value = value
```

`value` arrives as an `int`: every shipped component emits its values typed
(`dj-value-value:int="4"`), so a handler never starts with `int(value)`.

Change detection compares a plain component by that state (the #2900 rule
that already covered class-level components), budgeted like any container.
A component holding data can narrow the walk with
`fingerprint_fields = ("columns",)`: listed keys are walked, every other key
is a one-node leaf — a scalar compares by value, a container by identity, so
`self.table.rows = fetch()` is seen and `self.table.rows.append(x)` is not.
The data components that ship with djust declare theirs.

**One handler, several instances.** Give each instance a `name`; every event
it emits carries it as `dj-value-name`, so the handler knows which one spoke —
the same word an HTML form uses:

```python
class ReviewView(LiveView):
    def mount(self, request, **kwargs):
        self._ratings = [Rating(name=f"row-{row.pk}", value=row.stars) for row in rows]

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "ratings": self._ratings}

    @event_handler()
    def set_rating(self, value: int, name: str):
        for rating in self._ratings:
            if rating.name == name:
                rating.value = value
```

`event=` still renames the event (`Rating(event="rate_delivery")`); it is
the verb, `name` is the noun. Under the strict parameter contract the browser
sends `name` only to a handler that declares it (or has a `**` catch-all).

**Which shape when.** A fixed widget with behaviour of its own — tabs, an
accordion, a modal — is a
[class-level `LiveComponent`](../guides/components.md#class-level-components):
per-view state, its own handlers, routed by attribute name, like fields on a
`Form`. Anything data-driven or repeated — a rating per row, a chart, a
table — is a plain component held by the view: state in its kwargs, written
to by the view's handlers, identified by `name`, like a formset. Rebuilding a
component in a handler still works; it is no longer the taught shape.

Do not make a plain `Component` a class attribute: that is one shared object
across every user of the view. Class-level declaration is for
[`LiveComponent` descriptors](../guides/components.md#class-level-components),
which give each view its own state.

### One renderer

A stateless component draws through one renderer (#4002): its `template` string (the Rust
template engine) if it has one, else its `_render_custom()` Python method. The
`djust.components.ui` simple components use `_render_custom()`.

## LiveComponent (Stateful)

LiveComponents have their own mount/render lifecycle and can handle events independently. Use for self-contained widgets that manage their own state.

```python
from djust.components.base import LiveComponent
from djust.decorators import event_handler

class CounterWidget(LiveComponent):
    template = """
        <div>
            <button dj-click="decrement">-</button>
            <span>{{ count }}</span>
            <button dj-click="increment">+</button>
        </div>
    """

    def mount(self, **kwargs):
        self.count = kwargs.get("initial", 0)

    def get_context_data(self):
        return {"count": self.count}

    @event_handler()
    def increment(self):
        self.count += 1
        self.trigger_update()

    @event_handler()
    def decrement(self):
        self.count -= 1
        self.trigger_update()
```

**Critical rules:**

- Events inside a component route to it automatically: the client uses the nearest ancestor with `data-component-id`. Inline `template` components are wrapped in `<div data-component-id="…">` for you. For `template_name` components, put `data-component-id="{{ component_id }}"` once on the root element.
- Call `self.trigger_update()` after changing state
- `mount()` and `get_context_data()` have no-op defaults; override `get_context_data()` to expose state to the template

### Parent–Child Communication

Send events from a LiveComponent to its parent LiveView:

```python
class CounterWidget(LiveComponent):
    def mount(self, count=0, **kwargs):
        self.count = count

    @event_handler()
    def increment(self):
        self.count += 1
        self.trigger_update()
        self.send_parent("count_changed", {"count": self.count})
```

The parent receives it via `handle_component_event()`:

```python
class MyView(LiveView):
    def handle_component_event(self, component_id, event, data):
        if event == "count_changed":
            self.total = data["count"]
```

## Choose the owner

Pick the tool by who owns the behavior:

- **Browser presentation only** (show or hide, nothing for Python to read):
  native HTML such as `<details>` or `popover`, and no server component.
- **The page** (a row's action on a record): an ordinary `@event_handler()`
  that receives the record id.
- **A reusable widget that owns state and mechanics:** an interactive
  component, such as `djust.components.interactive.DropdownMenu`. It opens,
  closes and validates by itself, and reports typed outputs that your view
  subscribes to with `@menu.on.selected`. Available from djust 1.3 (not in the
  1.3.0rc1 pre-release).

See [Interactive Components](../guides/interactive-components.md).

## Built-in Components

### Stateful (LiveComponent)

```python
from djust.components import (
    AlertComponent,
    ModalComponent,
    TabsComponent,
    TableComponent,
    ButtonComponent,
    CardComponent,
    DropdownComponent,
    ProgressComponent,
    SpinnerComponent,
    PaginationComponent,
)
from djust.components.forms import ForeignKeySelect, ManyToManySelect
```

#### Alert

```python
self.alert = AlertComponent(message="Saved!", type="success", dismissible=True)
# Later:
self.alert.show("Error occurred!", "danger")
self.alert.dismiss()
```

#### Modal

```python
self.modal = ModalComponent(title="Confirm Delete", body="Are you sure?", show=False)
# Open/close:
self.modal.show()
self.modal.hide()
```

#### Tabs

```python
self.tabs = TabsComponent(
    tabs=[
        {"id": "overview", "label": "Overview", "content": "..."},
        {"id": "settings", "label": "Settings", "content": "...", "badge": "3"},
    ],
    active="overview",
)
self.tabs.activate_tab("settings")
```

#### Data Table

```python
self.table = TableComponent(
    columns=[
        {"key": "name", "label": "Name", "sortable": True},
        {"key": "email", "label": "Email"},
    ],
    rows=[{"name": "Alice", "email": "alice@example.com"}],
    striped=True,
    hoverable=True,
)
```

#### ForeignKey Select (with search)

```python
self.author = ForeignKeySelect(
    name="author",
    queryset=Author.objects.all(),
    label_field="name",
    searchable=True,
    search_fields=["name", "email"],
)
```

### Stateless (UI)

```python
from djust.components.components import (
    Accordion, Alert, Avatar, Badge, Breadcrumb, Button, Card,
    Dropdown, Icon, Modal, Pagination, Progress, Spinner,
    Switch, Tabs, Toast, Tooltip,
)
from djust.components.ui import (
    ButtonGroup, Checkbox, Divider, Input, ListGroup, NavBar,
    Offcanvas, Radio, Range, Select, Table, TextArea,
)
```

## Component Registry

```python
from djust.components import register_component, get_component, list_components

# Register a custom component
register_component("my_widget", MyWidgetComponent)

# Look up by name
cls = get_component("my_widget")

# List all registered components
all_components = list_components()
```

## Styling

djust components use the theme's CSS custom properties for styling. Color tokens are HSL triplets (the CSS wraps them as `hsl(var(--primary))`). Customize via:

```css
:root {
    --primary: 239 84% 67%;
    --success: 142 71% 45%;
    --destructive: 0 84% 60%;
    --radius: 0.5rem;
}
```

`--destructive` is a fill (it sits under `--destructive-foreground`). Anything that paints "error" as text or an icon reads `--destructive-text` instead, which the theme generator derives from `--destructive` so that it reaches 4.5:1 on the page in every preset and mode. Set it yourself only if you do not use the theme generator; the component stylesheet falls back to `--destructive` when it is absent. See [Accessibility](../guides/accessibility.md#error-text-uses---destructive-text-not---destructive). The same goes for `--primary`, `--info`, `--success` and `--warning`: they are fills, and anything that paints them as text reads `--primary-text`, `--info-text`, `--success-text` or `--warning-text` (fallback to the fill when absent); see [Accessibility](../guides/accessibility.md#primary-and-status-colours-as-text-use---primary-text---info-text---success-text---warning-text).

`--input` is the **border** of a form field (shadcn convention: `.border-input`), not its fill. A field's fill is `--input-background`, which the theme generator emits for every preset in light and dark mode and which defaults to the page `--background`, so `--foreground` text typed into a field reads at 4.5:1. Every field rule in the component stylesheet (`.form-input`, `.form-select`, `.form-textarea`, `.form-checkbox`, `.form-radio`, the combobox, search, tag, OTP, number-stepper and data-table inputs) and the framework overrides (`.form-control`, `.form-select`) read `--input-background`, falling back to `--card` when it is absent. djust.theming's own field classes (`.input`, `.select`, `.textarea`, and the Tailwind `.input`) and the djust.auth sign-in fields read it too, falling back to the page `--background`, and outline with `hsl(var(--input, var(--border)))`. To give fields a distinct fill, set it yourself:

```css
:root { --input-background: 210 20% 98%; }
[data-theme="dark"] { --input-background: 222 47% 9%; }
```

Those with an opaque fill read `--input-background` too; a component's own `--dj-*-bg` / `--dj-*-border` override still wins. A preset can set it through `extra_css_vars`. Never paint a field with `--input`: a test fails on any `background` that reads it.

Every djust field control (the rules above, the number stepper's outer box `.number-stepper-controls`, and the rich select, dependent select, currency, filter-bar, mentions, multi-modal, markdown, form-array, import-wizard, signature, prompt-editor and cron inputs) draws its **outline** from `--input`, written `hsl(var(--input, var(--border)))` so a theme without `--input` keeps its `--border` outline. `--border` stays the divider token: cards, tables, separators and the stepper's inner dividers keep it. For a visible field edge, give `--input` 3:1 against `--input-background` (WCAG 1.4.11); a custom preset is measured on it.

Field controls render in the page font. Browsers do not inherit `font-family` into `<input>`, `<select>`, `<textarea>` or `<button>`, so every text-bearing djust field control (the `.form-*` rules, the combobox, and djust.theming's `.input`, `.select` and `.textarea`) sets `font-family: inherit` and keeps its own size and line-height. Full-width field controls also set `box-sizing: border-box`, so their padding and border stay inside the container without a page-wide reset. The code-style controls stay monospace: the prompt editor, the cron input, the colour hex input and the markdown editor.

Buttons render in the page font too. Every clickable djust rule, meaning every rule that sets `cursor: pointer` (`.btn` and `.dj-btn`, the modal, sheet, toast and alert close buttons, tab and accordion triggers, pagination, dropdown, context-menu and option items, toggle groups, split buttons, and icon buttons), sets `font-family: inherit` and keeps its own size and weight. The generated `.btn-primary`, `.btn-secondary` and `.btn-destructive` utilities, the Tailwind `@apply` examples, the theme pack's `button` rule and the theme switcher's mode buttons and preset select do the same. A button inside a code surface, such as the JSON viewer's copy button, inherits that surface's monospace font. A test fails on any new `cursor: pointer` rule in the shipped stylesheets that sets no font family; native controls with no text (checkboxes, radios, the range input, colour swatches) are exempt.

A clickable rule that paints a background also sets its text colour, because a `<button>` does not inherit `color` and its label would otherwise be the browser's `buttontext` (black, unreadable on a dark theme). Each uses the foreground that pairs with its background: `--foreground` on `--background`, `--muted` or `--input-background`, `--card-foreground` on `--card`, `--accent-foreground` on `--accent`. A button with a transparent background sets `color: inherit` and takes the surrounding text colour. A test fails on a new clickable rule that sets a background without a colour.

Floating surfaces are opaque. Dialog-like surfaces (the modal panel, sheet, popconfirm, command palette, toast and tooltip) are `--card`, so a dialog matches the card-coloured fields inside it. Menus and lists sit on `--popover` with `--popover-foreground` text, like shadcn's DropdownMenu, Popover, Select and Command: the dropdown and context menus (and djust.theming's `.dropdown-menu`), the split-button menu, the popover, the notification dropdown, and every `role="listbox"` dropdown (the combobox, rich select, autocomplete, mentions and model selector lists). They fill with `hsl(var(--popover, var(--card)) / var(--overlay-surface-opacity, 1))`, so a theme without `--popover` keeps `--card`; the theme generator emits `--popover` for every preset. Their items (menu items, combobox options) take the menu's text colour. All of them keep their backdrop blur; for a translucent glass panel, set `--overlay-surface-opacity`:

```css
:root { --overlay-surface-opacity: 0.95; }
```

For the full component library and design system, install the extras:

```bash
pip install "djust[components,theming]"
```

The components live in `djust.components` and theming in `djust.theming`. The standalone `djust-components` and `djust-theming` packages are frozen compatibility shims; see [Migrating from the standalone packages](../guides/migration-from-standalone-packages.md).

## Known Limitations

- File-based templates (`template_name`) do **not** auto-wrap with `data-component-id`. Add the attribute manually on the root element.

## Next Steps

- [Events](./events.md) — event binding in templates
- [API Reference: Components](../api-reference/components.md) — full component API
