---
title: "Components"
slug: components
section: guides
order: 4
level: beginner
description: "Build reusable UI with stateless Components and interactive LiveComponents"
---

# Components

djust provides a two-tier component system: **Component** for fast, stateless rendering and **LiveComponent** for interactive widgets with state and event handlers. Both render server-side with no JavaScript build step.

For **styling**, djust follows manifesto principle #7: *"Strong opinions on security, state, transport. Zero opinions on CSS, markup, or design."* Components output semantic HTML -- you bring your own styling via CSS custom properties, Tailwind, Bootstrap, or plain CSS. The optional [`djust.components` template tag library](#djust-components-template-tag-library) and [`djust.theming`](#djust-theming) (installed with the `djust[components]` and `djust[theming]` extras) provide a style-agnostic component library and design system powered by CSS custom properties.

## Two Types of Components

|               | Component                               | LiveComponent                            |
| ------------- | --------------------------------------- | ---------------------------------------- |
| **State**     | None                                    | Full lifecycle (mount/update/unmount)    |
| **Events**    | None                                    | `dj-click`, `dj-submit`, etc.            |
| **Rendering** | Rust-accelerated (~1-10us)              | Template-based (~50-100us)               |
| **Use for**   | Badges, icons, cards, status indicators | Tables with sorting, modals, tabs, forms |

Pick `Component` when you just need HTML output. Pick `LiveComponent` when the component needs to react to user interaction.

## Stateless Components

### Your First Component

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

Use it in a LiveView:

```python
class DashboardView(LiveView):
    template_name = "dashboard.html"

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "status": StatusDot("green")}
```

In the template, `{{ status }}` calls `__str__()` which calls `render()`:

```html
<div dj-root>
    <h1>Server Status: {{ status }}</h1>
</div>
```

### One renderer per component

A `Component` draws through ONE renderer, the first it defines (#4002):

1. **`template`** -- an inline template, rendered by the Rust template engine with Django fallback
2. **`_render_custom()`** -- Python that returns the HTML string, for framework-specific markup
   (Bootstrap vs Tailwind) or a hot path: a plain f-string renders in a few microseconds

```python
from djust.components.base import Component

class Badge(Component):
    template = '<span class="badge bg-{{ variant }}">{{ text }}</span>'

    def __init__(self, text: str, variant: str = "primary"):
        super().__init__(text=text, variant=variant)

    def get_context_data(self):
        return {"text": self.text, "variant": self.variant}
```

Define one of the two, not both: `_render_custom()` is reached only when the class has no
`template` (a template that fails in the Rust engine is re-rendered by Django's engine, not by
`_render_custom()`). The `djust.components.ui` simple components (`Alert`, `Badge`, `Button` ...)
draw in `_render_custom()`; the Rust classes that used to back them (`RustBadge` ...) were removed
in #4002, which measured the Python renderer faster per construct-and-render (see
`docs/components/RUST_COMPONENTS.md`). A `_rust_impl_class` hook remains on `Component` for a
project's own native renderer; no djust class uses it.

**Attributes in a `template`.** A `{{ value }}` in the value of an attribute of a start tag (`class="btn-{{ variant }}"`, `<img src="{{ src }}">`) is escaped whatever the value is marked as and however it yields its text (a marked-safe string, a lazy one, an object whose text form is marked safe, a callable). In a URL attribute (`href`, `src`, `action` ...) the value is also judged with the scheme allowlist the Rust instance and `_render_custom()` use; a scheme outside it becomes `#`. That matters most for a lazy string (`gettext_lazy`, `format_lazy`): the Rust constructor takes plain text only, so such a value is drawn by the `template`.

A URL is judged as the whole value, in every way it can come out. A literal inside `{% if %}` / `{% for %}` may be skipped, so it never fixes the value (each branch is judged as a path of its own; a good value after a block-added literal is judged as if the block were skipped). A slot that can still choose the scheme (first in the value, or only scheme characters before it) is judged together with the literal text and the other slots (`href="{{ u }}"`, `href="{{ scheme }}:{{ rest }}"`). A slot after a top-level literal that already fixes the value (`href="/search?q={{ q }}"`, `href="http://{{ host }}/"`, `href="{% url 'x' %}?q={{ q }}"`) is escaped and not judged, so `foo:bar` and `host:port` are kept; a literal is read the way a browser reads it (character references decoded, tab and newline dropped), and a character reference the literal leaves unfinished (`href="&#10{{ s }}"`, `href="javascript&{{ s }}"`) does not fix the value: the slot's text could complete it, so the value is judged as printed, the literal and the slot's escaped text decoded together. Each value of a `{% cycle %}` of literals is a branch as well (`{% cycle ... as c %}` prints; only `... as c silent` does not). A value with more than 64 distinct paths, or a `{% now %}` before the slot, is judged slot by slot and fails closed: a slot with nothing before it is kept when its own text decides the scheme and the allowlist accepts it, a slot after anything else only when it starts with `/`, `?` or `#`; otherwise it becomes `#`. What is escaped but **not** judged, by decision, with one warning per component class (class and attribute names only): a URL value whose slot is a dotted path, a filtered expression, a `{% for %}` / `{% with %}` variable (the value only exists inside the engine at render time), that sits beside a tag that prints a context value or text this module does not follow (`{% firstof %}`, a `{% cycle %}` of variables, `{% trans %}`), or whose attribute name is built by tags (give the template a plain top-level name instead); a `srcset` with literal text or several slots; an unquoted value (quote it). In an attribute a number prints in its canonical form (`33.5`, not a localized `33,5`) and a date in its ISO form (`2026-01-02`); a callable that needs arguments prints nothing. `{% verbatim %}` and `{% comment %}` blocks, text between tags and a `{{ }}` in an attribute name are left as written.

**Text inside `<textarea>` and `<title>`, and in HTML comments (#3914).** The content of `<textarea>` and `<title>` is RCDATA: text in which character references are decoded, ended by the first matching end tag, so markup in a value written there can end the element (and `-->` ends a comment the same way). A `{{ value }}` in such text is therefore escaped **even when it is marked safe** (a marked-safe string, a lazy one, an object whose text form is marked safe, a callable returning one; also `{{ v|safe }}` and under `{% autoescape off %}`). `TextArea(value=...)` is the case that was reported. An ordinary value prints exactly as before: a plain name keeps the engine's own formatting (a date is localized, a number formatted); a dotted path or a filtered expression ends in `|force_escape`, so a date or number there prints in its canonical form (`2026-01-02`), as in an attribute. A callable in such a slot is called where the engine reaches the slot, so one in a branch that does not render is not called. The same text in an HTML comment changes as well: a marked-safe value in `<!-- {{ v }} -->` is now escaped.

**`<script>`, `<style>`, `<xmp>`, `<iframe>`, `<noembed>`, `<noframes>`, `<plaintext>` and `<noscript>` keep your markup.** Entities are not decoded in them, so HTML escaping is the wrong encoding there (`<script>var cfg = {{ cfg|safe }};</script>` must stay JSON), and the markup in them is yours. Nothing about them changes: a value (marked safe or not) prints as it did. To put data in a page, use `{{ data|json_script:"id" }}` (a script element, escaped for HTML) or a `data-*` attribute, and read it from your script. The scanner still knows the first seven as raw text (their content is not markup, so an `<a href="{{ u }}">` written inside `<xmp>` is not read as an attribute). `<noscript>` is markup where scripting is off: its attribute slots follow the attribute rule, and its text is ordinary text (escaped in a `Component`).

What is **not** covered, named by one warning per component class (class, tag, attribute and element names and a count; never an attribute value or anything from the context; a name is template text, so keep names static in a template you build per instance): a tag that prints text inside `<textarea>` / `<title>` / a comment, or in the ordinary text of a `Component` template (`{% firstof %}`, `{% cycle %}`, `{% blocktranslate %}` ...; escape what it prints); an `{% include %}` / `{% extends %}` of a template whose slots would need the rule (a literal name the loaders find, with no attribute slot and no escaped-text slot, is not reported); and shapes the scanner cannot follow like a browser does: an element name built by a tag (`<{{ tag }}>`), an end tag inside another block than its start tag (`{% if closed %}</textarea>{% endif %}`; a slot after an end tag whose name is followed by a token, `</textarea{{ x }}>`, is escaped as if still inside). A `<textarea>` opened inside `{% verbatim %}` is followed.

**`{% blocktranslate %}` blocks.** The variables of a translation block are keyed by the translation catalog (`%(name)s`), so the body is never rewritten (a rename would change the msgid). In an attribute value and in `<textarea>` / `<title>` / a comment the block is escaped as a whole: a variable it reads from the context is escaped around it, a `with` argument gets `|force_escape`, a `count` argument is a number, and the literal text prints as written. A block with `asvar` prints nothing, and `{{ name }}` of the variable it sets prints in an attribute or in `<textarea>` / `<title>` escaped exactly once (`Delete A &amp; B`, as Django prints it), and so is everything else the block prints: a marked-safe variable, and the block's own text (the msgid, or the translator's msgstr from the catalog). There djust is stricter than Django, which prints that text as it is: `{% blocktranslate asvar x %}Say "hi"{% endblocktranslate %}` in `title="{{ x }}"` prints `Say &quot;hi&quot;`, because a catalog is an input and markup in it must not end the attribute or the `<textarea>` (#3938). That holds where the slot is sure to read that block: one `asvar` block for the name, at the template's top level (not inside `{% if %}`, `{% for %}`, `{% with %}` ...), no other tag binding the name, no `{% extends %}`, the slot after the block. Anywhere else, and for a filtered expression (`{{ label|upper }}`, which Django escapes twice too), the text is escaped twice: never let out, but `&` prints as `&amp;amp;`. `{% translate ... as name %}` is not covered and is escaped twice the same way. The legacy `with expr as name` form cannot be rewritten and is named by the warning. A block in a URL attribute is escaped, not scheme-checked.

**Every other text slot of a `Component` template is escaped too (#3932).** A `{{ value }}` in ordinary text (`<span>{{ v }}</span>`, `<td>{{ row.v }}</td>`) is escaped whatever the value is marked as (a marked-safe string, a lazy one, a callable returning one; also `{{ v|safe }}`), like the same class drawn by its Rust instance. A plain value prints as before. A class that documents a parameter as markup lists its name in `markup_slots` (a `frozenset` on the class): that name keeps a marked-safe value's markup in a text slot. The shipped ones are `Modal` (`body`, `footer`), `Tooltip` (`content`) and `Offcanvas` (`body`), whose constructors already escape a plain string themselves. To print markup from your own `Component`, add the parameter to `markup_slots`, or use a `LiveComponent`. The tags `self.asset_tags()` returns (an `AssetTags`, the framework's own `<script>` / `<link>` markup) print as markup in ordinary text without either, so the [vendored-assets](vendored-assets.md) `{{ asset_tags }}` pattern keeps loading its library; in a `<textarea>` or `<title>` they are text like any value. In ordinary text a number or date from a dotted or filtered slot prints in its canonical form (`2026-01-02`), as in an attribute. A `{% %}` tag or a `{% blocktranslate %}` block in ordinary text is not a slot, so it is **not** escaped: a marked-safe value that `{% firstof v %}`, `{% cycle v w %}` or a `{% blocktranslate %}{{ v }}{% endblocktranslate %}` prints keeps its markup. The once-per-class warning names such a tag (`text:firstof`); use a `{{ v }}` slot for a value that may be marked safe.

**Inline templates of `LiveComponent` and class-level (`BoundComponent`) components follow the same rule (#3913).** Their `template` string is drawn by the same helper (`_render_inline_template`), so the attribute slots are escaped whatever the value is marked as, a URL attribute (`href`, `src`, `action`, `dj-navigate`, `dj-patch` ...) is judged with the scheme allowlist, and the text of `<textarea>` / `<title>` and of HTML comments is escaped, exactly as above, with one warning per component class. **What this changes in an existing inline template** (a before/after list, measured over a corpus of values and templates):

| in your template | before | now |
| --- | --- | --- |
| `<a href="{{ url }}">` with a state value `javascript:alert(1)` (or any scheme outside the allowlist) | printed as written | `href="#"` |
| `<p title="{{ v }}">` or `title="{{ v\|safe }}"` with a marked-safe value | the markup left the attribute | escaped, stays in the attribute (`mark_safe("a &amp; b")` prints `a &amp;amp; b`: pass plain text) |
| `<textarea>{{ v }}</textarea>` / `<title>` / `<!-- {{ v }} -->` with a marked-safe value | the markup printed | escaped |
| `<span>{{ v }}</span>` (ordinary text) with a marked-safe value, in a `Component` | the markup printed | escaped, like the Rust instance (a name in `markup_slots` keeps it) |
| `<span>{{ v }}</span>` (ordinary text) with a marked-safe value, in a `LiveComponent` / `BoundComponent` | the markup printed | **unchanged**: children and nested components are written there |
| a number or date in an attribute, or in a dotted / filtered slot of `<textarea>` | localized (`Jan. 2, 2026`, `33,5`) | canonical (`2026-01-02`, `33.5`) |
| `<script>`, `<style>`, `<xmp>`, `<noscript>` ... with `{{ v\|safe }}` | as written | **unchanged** |
| an ordinary URL (relative, `http(s):`, `mailto:`, `tel:`, a fragment, a query) | printed | **unchanged**, byte for byte |

Which schemes pass: relative URLs, `http`, `https`, `ftp`, `ftps`, `mailto` and `tel`; `data:image/...` only on an image source; `href="javascript:void(0)"` and `javascript:;` (an `href` only). Any other scheme (`sms:`, `whatsapp:`, `zoommtg:`, `webcal:`, `geo:`, `slack:` ...) becomes `#`, **silently** (nothing is logged). A link with a fixed scheme written in the template itself (`<a href="sms:+15551234">`) is not a slot and is not changed; a link whose scheme comes from data must use a scheme on the list. The scheme check applies where the slot is a plain top-level name; a dotted path (`{{ item.url }}`), a filtered expression, a `{% for %}` / `{% with %}` variable and a `{% blocktranslate %}` are only **escaped** (the warning names them), and the slots of an `{% include %}`d partial are neither escaped nor checked.

Two behaviours to know. A callable in a URL slot is called when the context is prepared, even if its branch does not render (it must be judged first); a callable in `<textarea>` / `<title>` text is called only where the engine reaches it. And a `BoundComponent` hashes its state to cache its render, which asks each value for its text form.

**A `template_name` file's own source follows the same rule (#3933).** A `LiveComponent` or class-level (`BoundComponent`) `template_name` file is read once, and the attribute slots written in the file itself are escaped whatever the value is marked as, a URL attribute is judged with the scheme allowlist, and the text of `<textarea>` / `<title>` and HTML comments is escaped, with one warning per component class (the warning says "template file"). A text slot keeps a marked-safe value's markup, as in an inline `LiveComponent` template. What the file gets from `{% extends %}` (the parent's slots) or `{% include %}` is not scanned and is named by the same warning as for an inline template; write the slots in the file itself. If the template backend does not expose the file's source, the file is drawn as before and named once. Not covered: a function component's `template_name` file (`@component(template_name=...)`) and the suspense fallback, which Django's `render_to_string` draws as your template says. The file's `{% if %}` blocks keep their dj-if markers; their ids (`if-<source hash>-n`) change once on upgrade for a file that has attribute slots, and the client re-mounts. A `template_name` file may name another template by a relative `./` or `../` name in `{% include %}` and `{% extends %}` (#4265); the name resolves against the file, as Django resolves it (an inline `template` string has no file to be relative to, so use an absolute name there).

### Updating a Component

Write the attribute. A plain component's constructor kwargs are its state,
an attribute write goes through to that state, and change detection compares
the component by it
([ADR-033](https://github.com/djust-org/djust/blob/main/docs/adr/033-plain-component-state-and-identity.md)),
so the handler below re-renders the dot:

```python
@event_handler()
def toggle_status(self):
    self.status.color = "red" if self.status.color == "green" else "green"
```

`.update(color=...)` does the same for several properties at once. Only the
constructor kwargs (and any declared `fingerprint_fields`) are state; an
attribute a subclass computes for itself in `__init__` is not.

The values a component emits arrive typed — a star renders
`dj-value-value:int="4"` and the handler receives `4`, not `"4"`. When a
component has to say which instance it is, give it a `name`:

```python
self.ratings = [Rating(name=f"row-{row.pk}", value=row.stars) for row in rows]

@event_handler()
def set_rating(self, value: int, name: str = ""):
    ...
```

Every trigger the instance renders then carries `dj-value-name="row-7"`.
Under the strict parameter contract the browser sends `name` only when the
handler declares it (or has a `**` catch-all), so a handler that does not need
the identity can omit it.
(Form-field components whose constructor already takes `name`, such as
`DatePicker`, use it as the HTML field name instead, and it is not stamped
on triggers.)
Components that render their own triggers do this through
`self.event_attrs(self.event, value=...)`, which is also what a custom
component should call instead of hand-writing `dj-click="…"`.

### Component IDs

Pass `id=` when the page needs a stable one:

```python
class MyView(LiveView):
    # A plain component is a declared field: one per view, rendered as {{ user_badge }}
    user_badge = state(default_factory=lambda: Badge("Admin", id="user-badge"))
    # self.user_badge.id => "user-badge"
```

The waterfall: explicit `id=` parameter > auto-generated from the attribute
name (only for a component held directly as a view attribute, which a legacy
view allows) > class name.

### Styling Components

Components are style-agnostic by default. Use CSS custom properties for themeable components:

```python
class Alert(Component):
    template = """
        <div class="dj-alert dj-alert--{{ type }}" role="alert">
            {{ message }}
        </div>
    """

    def __init__(self, message: str, type: str = "info"):
        super().__init__(message=message, type=type)
        self.message = message
        self.type = type

    def get_context_data(self):
        return {"message": self.message, "type": self.type}
```

Then style with CSS custom properties that adapt to any theme:

```css
.dj-alert {
    padding: var(--dj-spacing-3, 0.75rem);
    border-radius: var(--dj-radius, 8px);
    border: 1px solid var(--dj-border);
}
.dj-alert--success { background: var(--dj-success); color: white; }
.dj-alert--danger { background: var(--dj-danger); color: white; }
.dj-alert--info { background: var(--dj-info); color: white; }
```

This approach works with any styling system -- `djust.theming` presets, Tailwind, Bootstrap, or your own CSS. See [Styling & Theming](#djust-theming) below for the full design system.

> **Note:** The built-in components in `djust.components.ui` currently use `_render_custom()` with per-framework render methods (Bootstrap, Tailwind, Plain). This approach is being migrated toward CSS custom properties for true style independence. For new projects, prefer the [`djust.components` template tag library](#djust-components-template-tag-library), which is already style-agnostic.

## LiveComponents (Stateful)

### Your First LiveComponent

```python
from djust.components.base import LiveComponent

class CounterWidget(LiveComponent):
    template = """
        <div>
            <button dj-click="decrement" data-component-id="{{ component_id }}">-</button>
            <span>{{ count }}</span>
            <button dj-click="increment" data-component-id="{{ component_id }}">+</button>
        </div>
    """

    def mount(self, **kwargs):
        self.count = kwargs.get("initial", 0)

    @event_handler()
    def increment(self):
        self.count += 1
        self.trigger_update()

    @event_handler()
    def decrement(self):
        self.count -= 1
        self.trigger_update()

    def get_context_data(self):
        return {"count": self.count}
```

Key differences from `Component`:

- **`mount()`** is required -- set up initial state here
- **`get_context_data()`** is required -- return template variables
- **Event handlers** must be decorated with `@event_handler()` (same as LiveView). Wire them with `dj-click`, `dj-submit`, etc.
- **`data-component-id="{{ component_id }}"`** routes events to the right component instance
- **`trigger_update()`** tells the parent LiveView to re-render

### Using in a LiveView

```python
class DashboardView(LiveView):
    template_name = "dashboard.html"
    # A LiveComponent is declared in the class body; each view gets its own copy
    counter = CounterWidget(initial=10)
```

```html
<div dj-root>
    <h2>Counter</h2>
    {{ counter }}
</div>
```

`{{ counter }}` is the recommended spelling (see the note on component
rendering below); the markup is inserted as safe HTML on every render path.

The `component_id` is automatically set to the attribute name (`"counter"`) by the framework. No manual ID management needed.

### Class-level components

A component can also be declared **on the view class** with a `State` class
instead of `mount()`/`get_context_data()`. Each view instance gets its own
state; the attribute name is the `component_id`
([ADR-031](https://github.com/djust-org/djust/blob/main/docs/adr/031-class-level-component-rendering.md)):

```python
from djust import LiveView
from djust.components.descriptors.base import LiveComponent, TypedState
from djust.decorators import event_handler


class Tabs(LiveComponent):
    class State(TypedState):
        active: str = "overview"

    template = """
        <nav>
          <button dj-click="select" dj-value-value="overview">Overview</button>
          <button dj-click="select" dj-value-value="billing">Billing</button>
        </nav>
        <p>{{ active }}</p>
    """

    @event_handler()
    def select(self, value: str = ""):
        self.state.active = value


class SettingsView(LiveView):
    template = "<div dj-root>{{ nav }}</div>"

    nav = Tabs(active="overview")
```

What this gives you:

- **`view.nav`** is a *bound component*: `view.nav.active` reads and writes
  this view's state (`view.nav.state` is the `State` itself), and it is
  registered in `view._components` on first access, so it is routed and
  saved/restored with the session like any other component.
- **Handlers are ordinary `@event_handler` methods** on the component; inside
  one, `self.state` is the state of the view that received the event. Clicks
  inside the rendered markup carry the `component_id` automatically because
  `{{ nav }}` wraps the output in `<div data-component-id="nav">`.
- **The State is the template context.** `{{ nav }}` renders `template` (or
  `template_name`) with the state keys plus `component_id`; there is no
  `get_context_data()` on this path. A component without a template renders
  as its state's dict repr.
- Re-rendering is cached on the state's hash, so an unchanged component costs
  one hash per render. On the LiveView path `{{ nav }}` is the rendered HTML
  string, so string filters (`{{ nav|length }}`, `|upper`) act on the markup.

The built-in descriptors (`Accordion`, `Tabs`, `Modal`, ... in
`djust.components.descriptors`) declare no template: they use the same
mechanism with a `Meta.event` alias registered on the view, and the
`djust_components` template tags (`{% tabs %}`, `{% accordion %}`, ...) draw
their markup from the state.

Note that `isinstance(view.nav, Tabs.State)` is `False` -- the state is
`view.nav.state`.

#### Scoped events: patching only the component

An event that changes **only** a class-level component's state does not
re-render the page
([ADR-032](https://github.com/djust-org/djust/blob/main/docs/adr/032-component-scoped-rendering.md)).
After the handler runs, the runtime compares the view's assigns before and
after; if the component's slot is the one thing that changed and the view's
template is *component-opaque* for it, only the component is rendered and its
subtree is diffed and spliced into the page's VDOM. The client receives the
same `patch` frame it always did (the debug panel and `benchmark_event` see
`timing.scope == "component"` when timing is exposed), recovery and versions
stay consistent, and nothing changes in `client.js`. Whenever any condition
fails, the page renders as before -- the scoped path is exact or not taken.

A template is component-opaque for `nav` when every reference to it is the
bare `{{ nav }}`:

```django
{# scoped: the only read is the bare variable #}
<div dj-root><h1>{{ title }}</h1>{{ nav }}</div>

{# page render: another read of the component's state #}
<div dj-root>{{ nav }} <small>{{ nav.active }}</small></div>
<div dj-root>{{ nav|length }}</div>
<div dj-root>{% if nav %}{{ nav }}{% endif %}</div>
```

Also page-rendered: any other context value that changed with the event --
a view `@property`, a `get_context_data` override or a `@computed` that
derives something from `self.nav.active` is seen because the runtime
compares the render context, key by key, against the last render before it
takes the scoped path; an unresolved `{% include %}` / `{% extends %}` (the
partial could read the state); a handler that changes any other assign in
the same event; `self._force_full_html = True`; a pending `push_event`; and
`{{ nav }}` rendered more than once or inside a `dj-update="ignore"` /
`dj-virtual` region.

### Lifecycle

```
__init__(**kwargs)
    └─> mount(**kwargs)      # Set initial state
        └─> _mounted = True

render()                     # Called on each parent re-render
    └─> get_context_data()   # Provide template vars

unmount()                    # Cleanup when removed
    └─> _mounted = False
```

### Parent-Child Communication

**Props down**: Pass data to components via constructor kwargs or `.update()`.

**Events up**: Components send events to their parent LiveView with `send_parent()`.

```python
class TodoItem(LiveComponent):
    template = """
        <div dj-click="toggle" data-component-id="{{ component_id }}">
            <input type="checkbox" {% if completed %}checked{% endif %}>
            {{ text }}
        </div>
    """

    def mount(self, **kwargs):
        self.text = kwargs.get("text", "")
        self.completed = kwargs.get("completed", False)
        self.todo_id = kwargs.get("todo_id")

    @event_handler()
    def toggle(self):
        self.completed = not self.completed
        # Notify parent
        self.send_parent("todo_toggled", {
            "id": self.todo_id,
            "completed": self.completed,
        })

    def get_context_data(self):
        return {"text": self.text, "completed": self.completed}
```

The parent LiveView handles it:

```python
class TodoView(LiveView):
    todos = state([
        {"id": 1, "text": "Buy milk", "completed": False},
        {"id": 2, "text": "Write docs", "completed": True},
    ])

    def handle_component_event(self, component_id, event, data):
        if event == "todo_toggled":
            for todo in self.todos:
                if todo["id"] == data["id"]:
                    todo["completed"] = data["completed"]
```

### File-Based Templates

For complex HTML, use `template_name` instead of inline `template`:

```python
class UserCard(LiveComponent):
    template_name = "components/user_card.html"

    def mount(self, **kwargs):
        self.user = kwargs.get("user")
        self.show_actions = kwargs.get("show_actions", True)

    def get_context_data(self):
        return {
            "user": self.user,
            "show_actions": self.show_actions,
            "component_id": self.component_id,
        }
```

```html
<!-- templates/components/user_card.html -->
<div class="card" data-component-id="{{ component_id }}">
    <div class="card-body">
        <h5>{{ user.name }}</h5>
        <p>{{ user.email }}</p>
        {% if show_actions %}
        <button dj-click="edit_user"
                data-component-id="{{ component_id }}">Edit</button>
        {% endif %}
    </div>
</div>
```

Note: When using `template_name`, the component ID wrapper `<div data-component-id="...">` is **not** added automatically. Include `data-component-id="{{ component_id }}"` in your template root element.

## Built-in Components

djust ships with a library of ready-to-use components. All adapt to your CSS framework automatically.

### Browsing the catalogue

Every component has a page that renders it live, on your own server, in your
own theme. Include the theming URLs and open `/theme/components/`:

```python
# urls.py
path("theme/", include("djust.theming.urls")),
```

Each page shows the component running, the option chips you can flip to see
the variants, the two files you would write to use it (the view and the
template line), its parameters, the events it sends to your view, its
accessibility rules and where to override its styles. `/` focuses the search
box. The pages are LiveViews, so the previews are the real component on a
real server rather than a screenshot.

The catalogue is gated like the theme gallery: `DEBUG`, or a staff user, or
`DJUST_THEMING_GALLERY_PUBLIC = True` for a site that publishes it. The theme
presets live beside it at `/theme/themes/`.

Prefer to read rather than click? The same components are written up at
[docs.djust.org/reference/components/](https://docs.djust.org/reference/components/),
generated from the same registry, and every catalogue page links to its
entry there.

Link to the catalogue with a plain `href`: these pages bring their own
stylesheet and script in `<head>`, so `dj-navigate` would fall back to a full
page load after a wasted round trip
([why](navigation.md#when-the-destination-has-a-different-page-shell)).

**Hosting the catalogue inside your own site.** The pages render inside
`djust_theming/catalogue/_document.html`. Ship a template at that path from an
app listed *before* `djust.theming` in `INSTALLED_APPS` and yours wins: put
your own navigation in it, include
`{% include "djust_theming/catalogue/_assets.html" %}` in the `<head>`, load
`djust_theming/js/catalogue.js`, and render `{% block body %}` — that block is
where the catalogue puts its mount root, sidebar and content, all of which
must stay inside it. Everything else in the file is the framework's own
chrome, so replacing the file replaces the topbar too and your page renders
one navigation rather than two.

### UI Components

| Component           | Type          | Description                                                                                                                                                                                                                         |
| ------------------- | ------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `AlertComponent`    | LiveComponent | Dismissible alerts with `.show()` / `.dismiss()`                                                                                                                                                                                    |
| `BadgeComponent`    | LiveComponent | Interactive badges                                                                                                                                                                                                                  |
| `Badge`             | Component     | Stateless badges (faster)                                                                                                                                                                                                           |
| `ButtonComponent`   | LiveComponent | Buttons with disable/enable                                                                                                                                                                                                         |
| `Button`            | Component     | Stateless buttons                                                                                                                                                                                                                   |
| `CardComponent`     | LiveComponent | Cards with dynamic content                                                                                                                                                                                                          |
| `Card`              | Component     | Stateless cards                                                                                                                                                                                                                     |
| `DropdownComponent` | LiveComponent | Dropdown menus                                                                                                                                                                                                                      |
| `ModalComponent`    | LiveComponent | Show/hide modals programmatically                                                                                                                                                                                                   |
| `ProgressComponent` | LiveComponent | Progress bars with `.set_value()` / `.increment()`                                                                                                                                                                                  |
| `SpinnerComponent`  | LiveComponent | Loading indicators with `.show()` / `.hide()`                                                                                                                                                                                       |
| More stateless:     | Component     | `Accordion`, `Avatar`, `Breadcrumb`, `ButtonGroup`, `Checkbox`, `Divider`, `Icon`, `Input`, `ListGroup`, `NavBar`, `Offcanvas`, `Pagination`, `Radio`, `Range`, `Select`, `Switch`, `Table`, `Tabs`, `TextArea`, `Toast`, `Tooltip` |

### Layout Components

| Component         | Type          | Description                              |
| ----------------- | ------------- | ---------------------------------------- |
| `TabsComponent`   | LiveComponent | Tabbed navigation with `.activate_tab()` |
| `NavbarComponent` | LiveComponent | Navigation bars with `.set_active()`     |

### Data Components

| Component             | Type          | Description                            |
| --------------------- | ------------- | -------------------------------------- |
| `TableComponent`      | LiveComponent | Sortable data tables with `.sort_by()` |
| `PaginationComponent` | LiveComponent | Page navigation                        |

### Form Components

| Component          | Type          | Description                                      |
| ------------------ | ------------- | ------------------------------------------------ |
| `ForeignKeySelect` | LiveComponent | Django ForeignKey field with search/autocomplete |
| `ManyToManySelect` | LiveComponent | Django M2M field with checkboxes or multi-select |

### Usage Examples

**Alert:**

```python
def mount(self, request, **kwargs):
    self.alert = AlertComponent(
        message="Changes saved!",
        type="success",
        dismissible=True,
    )

@event_handler()
def save(self):
    # ... save logic ...
    self.alert.show("Changes saved!", "success")

@event_handler()
def on_error(self):
    self.alert.show("Something went wrong", "danger")
```

**Modal:**

```python
def mount(self, request, **kwargs):
    self.confirm_modal = ModalComponent(
        title="Confirm Delete",
        body="This action cannot be undone.",
        show=False,
        size="md",  # sm, md, lg, xl
    )

@event_handler()
def delete_clicked(self):
    self.confirm_modal.show()

@event_handler()
def dismiss(self):
    self.confirm_modal.hide()
```

**Tabs:**

```python
from djust.components.layout import TabsComponent

def mount(self, request, **kwargs):
    self.tabs = TabsComponent(
        tabs=[
            {"id": "overview", "label": "Overview", "content": "..."},
            {"id": "settings", "label": "Settings", "content": "..."},
            {"id": "logs", "label": "Logs", "content": "...", "badge": "3"},
        ],
        active="overview",
        variant="tabs",  # "tabs" or "pills"
    )
```

**Data Table:**

```python
from djust.components import TableComponent

def mount(self, request, **kwargs):
    self.users_table = TableComponent(
        columns=[
            {"key": "name", "label": "Name", "sortable": True},
            {"key": "email", "label": "Email"},
            {"key": "role", "label": "Role", "sortable": True},
        ],
        rows=list(User.objects.values("name", "email", "role")),
        striped=True,
        hoverable=True,
    )
```

**ForeignKey Select:**

```python
from djust.components.forms import ForeignKeySelect

def mount(self, request, **kwargs):
    self.category = ForeignKeySelect(
        name="category",
        queryset=Category.objects.all(),
        label_field="name",
        label="Category",
        required=True,
        searchable=True,
        search_fields=["name"],
    )
```

## Component Registry

LiveComponent classes can be registered by name for dynamic lookup (`register_component` rejects plain `Component` subclasses with `TypeError`):

```python
from djust.components import register_component, get_component, list_components

# Register a custom LiveComponent (CounterWidget from above)
register_component("counter", CounterWidget)

# Look up by name
cls = get_component("counter")

# List all registered components
for name, cls in list_components().items():
    print(f"{name}: {cls.__name__}")
```

All built-in LiveComponents are auto-registered: `alert`, `badge`, `button`, `card`, `dropdown`, `modal`, `progress`, `spinner`, `tabs`, `table`, `pagination`.

## Writing Custom Components

### Stateless: Extend `Component`

Use when you need fast rendering with no interaction:

```python
from djust.components.base import Component

class PriceBadge(Component):
    template = """
        <span class="price {% if on_sale %}price--sale{% endif %}">
            {% if on_sale %}<s>{{ original }}</s> {% endif %}
            {{ current }}
        </span>
    """

    def __init__(self, current: str, original: str = "", on_sale: bool = False):
        super().__init__(current=current, original=original, on_sale=on_sale)
        self.current = current
        self.original = original
        self.on_sale = on_sale

    def get_context_data(self):
        return {
            "current": self.current,
            "original": self.original,
            "on_sale": self.on_sale,
        }
```

### Stateful: Extend `LiveComponent`

Use when the component needs to handle events or manage state:

```python
from djust.components.base import LiveComponent

class SearchBox(LiveComponent):
    template = """
        <div data-component-id="{{ component_id }}">
            <input type="text" dj-input="on_search"
                   data-component-id="{{ component_id }}"
                   value="{{ query }}" placeholder="Search...">
            {% if loading %}
                <span class="spinner-border spinner-border-sm"></span>
            {% endif %}
            <ul>
            {% for result in results %}
                <li dj-click="select_result"
                    data-component-id="{{ component_id }}"
                    dj-value-id="{{ result.id }}">
                    {{ result.name }}
                </li>
            {% endfor %}
            </ul>
        </div>
    """

    def mount(self, **kwargs):
        self.query = ""
        self.results = []
        self.loading = False
        self.search_fn = kwargs.get("search_fn")  # Callable for searching

    @event_handler()
    def on_search(self, value: str):
        self.query = value
        if len(value) >= 2 and self.search_fn:
            self.loading = True
            self.results = self.search_fn(value)
            self.loading = False
        else:
            self.results = []
        self.trigger_update()

    @event_handler()
    def select_result(self, id: int):
        self.send_parent("result_selected", {"id": id})

    def get_context_data(self):
        return {
            "query": self.query,
            "results": self.results,
            "loading": self.loading,
        }
```

### Checklist

When building a custom component:

- [ ] `@event_handler()` on every method wired to a `dj-*` event
- [ ] Each event handler declares the parameters its binding sends (no `**kwargs` unless it reads one)
- [ ] `data-component-id="{{ component_id }}"` on every element with `dj-*` events
- [ ] `trigger_update()` after state changes that should re-render
- [ ] `send_parent()` for events the parent needs to know about
- [ ] `get_context_data()` returns all variables used in the template
- [ ] `mount()` initializes all state -- don't rely on class-level defaults for mutable objects

## Template Tips

**Inline vs file-based templates:**

- Use inline `template = "..."` for small components (< 20 lines of HTML)
- Use `template_name = "components/my_widget.html"` for complex HTML
- Both inline `template` and file-based `template_name` render through djust's Rust engine. A `template_name` that uses `{% extends %}` falls back to Django's engine.
- `{% if %}` / `{% elif %}` / `{% else %}` chains are supported in both.

**Components in templates render via `{{ component }}`** -- the `__str__` method calls `render()` automatically, and this is the canonical spelling for both `Component` and `LiveComponent`; every example in these docs uses it ([#2634](https://github.com/djust-org/djust/issues/2634)). `{{ component.render }}` still resolves (it's the same underlying call) but isn't preferred: it goes through Django's nullary auto-call rather than `__str__`. As of [#2503](https://github.com/djust-org/djust/issues/2503), the two spellings render **identical output** on every render path -- verified directly, not assumed.

> A component's markup is inserted **unescaped on all four render paths** (`DjustTemplateBackend`, the two standalone `render_template` entry points, and the LiveView path) -- no `|safe` needed. An earlier version of this note said the opposite while [#2501](https://github.com/djust-org/djust/issues/2501) was open; it is closed, and the four paths were re-measured for ADR-031.

## djust-components (Template Tag Library)

The `djust.components` app ships a library of style-agnostic UI components as Django template tags. Unlike the Python component classes in `djust.components.ui`, these use CSS custom properties for all styling -- no hardcoded Bootstrap or Tailwind classes.

### Installation

```bash
pip install "djust[components]"
```

```python
# settings.py
INSTALLED_APPS = [
    "djust.components",
    # ...
]
```

```html
<!-- base template -->
<link rel="stylesheet" href="{% static 'djust_components/components.css' %}">
```

With `{% theme_head %}` in the base template, set
`LIVEVIEW_CONFIG = {"theme": {"component_catalog_css": True}}` instead of
writing the `<link>` yourself: `theme_head` then links the same file with a
cache-busting version. Only the value `True` opts in. One page can decide for itself with
`{% theme_head component_catalog=True %}` (or `=False`); the `{{ theme_head }}`
context variable from `djust.theming.context_processors.theme_context` takes no
arguments and always follows the project setting.

### Usage

```html
{% load djust_components %}

{% modal id="confirm" title="Are you sure?" open=modal_open %}
  <p>This action cannot be undone.</p>
  <button dj-click="confirm_delete">Delete</button>
  <button dj-click="close_modal">Cancel</button>
{% endmodal %}

{% tabs id="settings" active=active_tab event="set_tab" label="Settings" %}
  {% tab id="general" label="General" %}
    General settings content
  {% endtab %}
  {% tab id="security" label="Security" icon="🔒" %}
    Security settings content
  {% endtab %}
{% endtabs %}

{# The selected tab in the URL: each tab is a dj-patch to ?section=<id>, #}
{# and handle_params sets active_tab from request.GET["section"]. #}
{% tabs id="settings" active=active_tab param="section" label="Settings" %}
  {% tab id="general" label="General" %}...{% endtab %}
  {% tab id="security" label="Security" %}...{% endtab %}
{% endtabs %}

{% card title="Dashboard" variant="elevated" %}
  Card content here
{% endcard %}

{% badge label="Online" status="online" pulse=True %}

{% progress value=75 label="Upload" color="success" %}

{% data_table rows=rows columns=columns sort_by=sort_by sort_desc=sort_desc %}

{% toast_container toasts dismiss_event="dismiss_toast" %}
```

### Events a tag sends

A tag's controls send an event to the view that renders it: `{% modal %}`'s ×
sends `close_modal`, `{% expandable_text %}`'s "Read more" sends
`toggle_expand`. Every event needs a handler on the view; one with none is
refused ("Event rejected"). For the UI state a tag keeps (open, expanded, the
current step or image), declare the matching component from
`djust.components.descriptors` on the view and pass its state to the tag. It
answers the tag's default events, so you write no handler. These are the state
components (as `Modal` and `Dropdown` already are): import them from
`djust.components.descriptors`. Several share a name with a different class
under `djust.components` (`from djust.components import Alert` is the older
`Alert` component, not this one).

```python
from djust import LiveView
from djust.components.descriptors import ExpandableText, Modal


class ArticleView(LiveView):
    template_name = "article.html"
    confirm = Modal()
    bio = ExpandableText()
```

```html
{% modal title="Delete?" open=confirm.is_open %}...{% endmodal %}
{% expandable_text expanded=bio.expanded %}{{ article.bio }}{% endexpandable_text %}
```

| Tag | Events it sends by default | Answered by (`from djust.components.descriptors import …`) |
|---|---|---|
| `{% modal %}` | `close_modal` (also `open_modal`) | `Modal` |
| `{% sheet %}`, `{% bottom_sheet %}` | `close_sheet` (also `open_sheet`) | `Sheet` |
| `{% carousel %}` | `carousel_prev`, `carousel_next`, `carousel_go` | `Carousel(total=N)` |
| `{% tabs %}` | `set_tab` (none with `param=`, which draws links) | `Tabs` |
| `{% accordion %}` | `accordion_toggle` | `Accordion` |
| `{% dropdown %}` | `toggle_dropdown` (also `close_dropdown`) | `Dropdown` |
| `{% lightbox %}` | `close_lightbox`, `lightbox_navigate` (also `open_lightbox`) | `Lightbox` (give it `total` so previous and next wrap) |
| `{% command_palette %}` | `close_palette` (also `open_palette`); `palette_search` | `CommandPalette`; your view |
| `{% export_dialog %}` | `close_export` (also `open_export`); `export` | `ExportDialog`; your view |
| `{% announcement_bar dismissible=True %}` | `dismiss_announcement` | `AnnouncementBar` (render the bar only while `dismissed` is false) |
| `{% nav_menu %}` | `toggle_nav` | `NavMenu` (`mobile_open`) |
| `{% expandable_text %}` | `toggle_expand` | `ExpandableText` (`expanded`) |
| `{% truncated_list %}` | `toggle_list` | `TruncatedList` (`expanded`) |
| `{% markdown_textarea %}` | `toggle_preview` | `MarkdownTextarea` (`preview`) |
| `{% stepper %}`, `{% wizard %}` | `set_step` | `Stepper(active=0)` for `stepper`, which counts by index; `Stepper(active="<first step id>")` for `wizard`, which sends step ids |
| `{% dropdown_menu %}` | `toggle_menu` | `Dropdown` (`open=menu.is_open`); the items send your events |
| `{% split_button %}` | `toggle_split_menu`; its `event` and the options' events | `Dropdown` (`is_open=menu.is_open`); your view |
| `{% sidebar %}` | `toggle_sidebar` | `Sidebar` (`collapsed`) |
| `{% notification_center %}` | `toggle_notifications`; `mark_notification_read`, `clear_notifications` | `NotificationCenter` (`is_open=bell.is_open`); your view |
| `{% notification_popover %}` | `toggle_notifications`; `mark_read` | `NotificationCenter` (`open=bell.is_open`); your view |
| `{% tree_view %}` | `tree_expand`; `tree_select` | `TreeView` (`expanded=tree.expanded`); your view |
| `{% alert dismissible=True %}`, `{% page_alert dismissible=True %}` | `dismiss_alert` | `Alert` (render it only while `dismissed` is false) |
| `{% toast_container %}` | `dismiss_toast` | `Toasts` (`{% toast_container toasts.toasts %}`; add one with `self.toasts.show("Saved", type="success")`) |
| `{% date_picker %}` | `date_prev_month`, `date_next_month`; `date_select` | `DatePicker` (`year=cal.year month=cal.month`); your view |
| `{% cookie_consent %}` | `accept_cookies` | your view: it records the consent |

"Your view" means an `@event_handler` of that name: what a search matches, what
an export contains, what a menu item or a selected tree node does, which date
was picked, which notifications are read and where consent is stored are the
application's. An
`@event_handler` of the same name on the view also replaces a component's
answer (to validate a step before moving on, say), and renaming the event
(`close_event="shut_dialog"`) makes it yours to answer.

A close or dismiss control is optional: `close_event=None` leaves it out of
`{% modal %}`, `{% sheet %}`, `{% bottom_sheet %}`, `{% lightbox %}`,
`{% command_palette %}` and `{% export_dialog %}` (no ×, no backdrop click, no
Cancel), as `dismiss_event=None` does from `{% announcement_bar %}`,
`{% page_alert %}` and `{% toast_container %}` and `event=None` from
`{% alert %}`. `False` and `""` mean the same: none of the three is an event
name. The dialog then closes only when your view sets it closed: on
`{% modal native=True %}` the browser's own Escape and backdrop click are
refused too, and a close the browser lets through anyway is undone while the
view still has the dialog open. Every other event argument names the control the tag is for (a toggle, a
step, previous and next), which it always draws: there `None`, `False` or `""`
draws a control that sends `None`, which nothing answers, and `manage.py check`
reports it. Leave the argument out to send the default event.

A component answers an event without `component_id` only when the view
declares one component of that type. With two (`confirm = Modal()` and
`delete = Modal()`), each tag must say which one it drives with
`component_id="confirm"`. Every tag in the table above that a component answers
takes `component_id=`, as do `{% tooltip %}` and `{% collapsible %}`. Only the controls the component
answers carry it; a control that sends your view's event (a search, a menu item,
a picked date) does not, so that event still reaches your handler. Over the
page-POST fallback (no socket and no SSE) an event carrying `component_id` is
routed the same way, including when the POST mounts the view afresh (nothing
saved for the tab yet).

`Carousel` needs `total`, the number of slides: declare `Carousel(total=5)` or
set `self.slides.total = len(images)` in `mount()`. Without it previous, next
and the dots do nothing, and the first click logs a warning that names the
component.

`manage.py check` reports, as `djust.T019`, a tag in a view's template whose
event nothing on the view answers: for example `{% modal open=show %}` on a
view that declares no `Modal` and has no `close_modal` handler. A tag that
sends an event given by a variable is not checked.

Three tag arguments name events that are not sent to the view, so they need no
handler: `stream_event` (`{% streaming_text %}`, `{% live_counter %}`,
`{% conversation_thread %}`) and `loading_event` (`{% await %}`) name what the server
pushes to the component, and `{% scroll_spy %}`'s `active_event` names the
browser event `djust:section_changed` it dispatches on its element for page
scripts.

### Available Components

| Tag                                        | Description                          |
| ------------------------------------------ | ------------------------------------ |
| `{% modal %}`                              | Overlay dialog with backdrop blur    |
| `{% tabs %}` / `{% tab %}`                 | Content switching with active state  |
| `{% accordion %}` / `{% accordion_item %}` | Expandable sections                  |
| `{% dropdown %}`                           | Toggle menu                          |
| `{% toast_container %}`                    | Server-push notifications            |
| `{% tooltip %}`                            | Hover tooltip                        |
| `{% progress %}`                           | Animated progress bar                |
| `{% badge %}`                              | Status indicator with optional pulse |
| `{% card %}`                               | Content container                    |
| `{% data_table %}`                         | Sortable table with pagination       |
| `{% pagination %}`                         | Page navigation                      |
| `{% avatar %}`                             | User avatar with initials fallback   |

#### Styles for `{% badge %}`, `{% avatar %}`, `{% progress %}` and `{% toast_container %}`

These tags render BEM class names, styled in
`djust_components/components.css` (the file the `<link>` above loads, and the
one `{% theme_head %}` links when `LIVEVIEW_CONFIG["theme"]["component_catalog_css"]`
is `True`; off by default since 2.0, #4003). The
rules are on the active theme's tokens, so the components follow light and
dark mode. The status colour goes on the fill, border, dot or bar, and every
label stays on `--foreground`, so no label's contrast depends on a status hue.

```html
<span class="dj-badge dj-badge--error">
  <span class="dj-badge__dot dj-badge__dot--pulse" aria-hidden="true"></span>
  <span class="sr-only">Status: error</span>
  <span class="dj-badge__label">Failed</span>
</span>
```

A badge whose status is not `default` writes `Status: <status>` for screen
readers. `sr_label` names that text instead, and `sr_label=""` drops it, for a
label that already says the state:

```django
{% badge label="High" status="error" sr_label="Priority" %}  {# read "Priority High" #}
{% badge label="Completed" status="online" sr_label="" %}     {# read "Completed" #}
```

When every badge's label already says the state, set a project-wide default
instead of passing `sr_label` on each call. A call's own `sr_label` still wins:

```python
# settings.py
DJUST_COMPONENTS_BADGE_SR_LABEL = ""  # no screen-reader prefix unless a call names one
```

Leaving the setting out keeps `Status: <status>`.

| Tag | Classes it renders |
| --- | --- |
| `{% badge %}` | `dj-badge`, `dj-badge--<status>` (`default`, `online`, `offline`, `warning`, `error`, `info`), `dj-badge__dot`, `dj-badge__dot--pulse`, `dj-badge__label` |
| `{% avatar %}` | `dj-avatar`, `dj-avatar--<size>`, `dj-avatar__img`, `dj-avatar__initials`, `dj-avatar__status`, `dj-avatar__status--<status>` |
| `{% progress %}` | `dj-progress`, `dj-progress--<size>`, `dj-progress__header`, `dj-progress__label`, `dj-progress__value`, `dj-progress__track`, `dj-progress__fill`, `dj-progress__fill--<color>`, `dj-progress-w-<0..100>` |
| `{% toast_container %}` | `dj-toast-container`, `dj-toast`, `dj-toast--<type>`, `dj-toast__icon`, `dj-toast__message`, `dj-toast__dismiss` |

To restyle one, write a rule for the same class after the stylesheet. The
similarly named `.badge-online` / `.badge-pulse` rules belong to other badge
markup, and `.dj-badge-danger` (single dash) to the `Badge` Python class.
The `Toast` Python class renders single-dash names (`dj-toast-<type>`,
`dj-toast-message`, `dj-toast-dismiss`), styled in the same file, which also
reads the `--dj-toast-*` properties its docstring lists (`--dj-toast-bg`,
`--dj-toast-success-border`, …), each falling back to a theme token.
`{% toast_container %}` toasts read only the six base properties
(`--dj-toast-bg`, `-fg`, `-border`, `-radius`, `-padding`, `-shadow`), not
the per-type ones.

### Roles, keyboard and strict CSP of four components

All of these render the same markup under the Django engine (the first HTTP render) and the Rust
engine (every socket render).

- **`{% progress %}`** draws its fill with a width class, `dj-progress-w-0` to `dj-progress-w-100`
  (one per whole percent, in `components.css`), and never with `style="width:N%"`: a
  `style-src` without `'unsafe-inline'` refuses an inline `style` attribute, and the bar drew empty.
  The track is `role="progressbar"` with `aria-valuenow`, `aria-valuemin`, `aria-valuemax` and an
  `aria-label` (the `label=`; an unlabelled bar has no name, so give one). `value` is clamped to 0-100; the `Progress` class
  draws to the whole percent and keeps the exact value in `aria-valuenow`. The Bootstrap/Tailwind
  `djust.components.ui.Progress` (and `Progress`) carry the same width class, and
  by default also their inline width; with `LIVEVIEW_CONFIG["csp_strict"]` only the class,
  and their height as a `data-dj-style-height` the client applies (see "Free-form style values
  under a strict CSP" in the security guide).
- **`{% stepper %}`** is an `<ol class="stepper">` of `<li class="stepper-step">`, each holding a
  `<button type="button">` (focusable, Enter and Space activate it, never submits a form). The
  current step is `aria-current="step"`; a completed step that is not the current one adds a
  visually hidden "(completed)".
- **`{% status_indicator %}`** is a plain `<span>`: a label that is part of the page is not a
  status message. Pass `live=True` (also on the `StatusIndicator` class) for the one indicator that
  changes in place; it then renders `role="status"`.
- **`{% dj_radio_group name="plan" label="Plan" options=plans value=plan event="set_plan" %}`**
  renders a `<fieldset role="radiogroup">` named by its `<legend>`, one input with its own
  `<label for>` per option (ids `<group>_<index>`, never the value), `aria-required` for
  `required=True`, and `helper=` / `error=` as the group's `aria-describedby` (an error also sets
  `aria-invalid`). `options` is a list of `{"value", "label", "disabled"}` dicts, `(value, label)`
  pairs or plain values; `field=form.plan` fills everything, choices included, from a `BoundField`.
  A single `{% dj_radio %}` is still one loose radio: put it inside your own
  `<fieldset><legend>`.

### `{% data_table %}`: one implementation on both engines (#3869)

`{% data_table %}` is drawn by one implementation, the native handler (`DataTableHandler` in
`djust/components/rust_handlers.py`), under Django's template engine and under the Rust engine. The
Django engine's tag takes the same arguments and calls the handler with them, so a template draws
the same markup, and every feature the tag accepts is available under DjangoTemplates: expandable
rows (`on_table_expand`), editable columns and rows, export and import, column reordering,
resizing and visibility, density, grouping, copy, row drag, frozen columns, virtual scroll,
footer aggregations, conditional formatting. Rows and columns reach the handler the way the Rust
engine hands them (a model is its serialised dict, so the exposure floor applies).

`djust_components/table.html` no longer exists: a project override of it has no effect, and the
filters only it used (`table_cell`, `table_href`, `table_has_href`, `table_width`,
`table_width_attrs`) are removed. The markup is the handler's, not the old template's (no whitespace between elements,
`data-row-key` on rows, the handler's classes and wrappers); CSS or tests written against the old
markup may need new selectors. A table with `row_click_event` or `row_url` loads
`/static/djust_components/data-table-row-click.js` with a fixed `/static/` prefix, as the handler
always did; a project with another `STATIC_URL` serves that file from `/static/` or loads it
itself.

### `{% data_table %}` row-level navigation (#1111)

Two ways to make whole rows clickable for navigation. Both render
`role="button"`, `tabindex="0"`, and `cursor:pointer` on every row, and
both respect Enter / Space for keyboard activation. Clicks inside
nested interactive descendants (`<a>`, `<button>`, `<input>`,
`<label>`, `<select>`, `<textarea>`) are short-circuited so they
**never** trigger row navigation.

**Option B — `row_click_event` (preferred, LiveView-idiomatic)**: each
`<tr>` fires a djust event with `dj-value-value=row[row_click_value_key]`.
Your `@event_handler` receives the row's value as `value` (a string) and can
use `self.live_redirect(...)` to navigate over the existing LiveView
connection (the target must be a LiveView; for any other page, render a
normal link instead), or do anything else:

```python
from djust import LiveView, state
from djust.decorators import event_handler
from django.urls import reverse

class ClaimsListView(LiveView):
    template_name = "claims/list.html"
    columns = state([
        {"key": "claim_number", "label": "Claim #"},
        {"key": "status", "label": "Status"},
    ])

    def mount(self, request, **kwargs):
        self.rows = list(Claim.objects.values("id", "claim_number", "status"))

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "rows": self.rows}

    @event_handler()
    def open_claim(self, row_key: str = ""):
        self.live_redirect(reverse("claims:detail", kwargs={"claim_id": row_key}))
```

```django
{% data_table rows=rows columns=columns
              row_click_event="open_claim"
              row_click_value_key="id" %}
```

`row_click_value_key` defaults to `"id"`; override for slug-based
routing (e.g. `"uuid"`, `"slug"`).

**Option A — `row_url` (static-URL fallback)**: each `<tr>` gets
`data-href` from a row dict key; the component JS module navigates via
`window.location.assign(href)` on click / Enter / Space. Use when the
target URL is computed once in the view and doesn't need a server
round-trip:

```python
def get_context_data(self, **kwargs):
    ctx = super().get_context_data(**kwargs)
    ctx["rows"] = [
        {"claim_number": "C-001", "claim_url": reverse("claims:detail", args=[1])},
    ]
    ctx["columns"] = [{"key": "claim_number", "label": "Claim #"}]
    return ctx
```

```django
{% data_table rows=rows columns=columns row_url="claim_url" %}
```

`row_click_event` takes precedence when both are set.

A column can be a link too: `{"key": "claim_number", "label": "Claim #", "link": "claim_url",
"link_class": "text-blue"}` draws the cell as `<a href>` of the row's `claim_url` value
(`link_class` is optional). `row_url` and `link` are drawn the same way by every render (one
implementation on both engines, below), with two rules: the URL goes through the same scheme
allowlist on the server, so `javascript:`, `data:` and other non-navigation schemes become `#`
before they reach the page, and a `None` / `""` / `0` / `False` `row_url` or `link` draws nothing
(it is not the key `"None"`). A row whose URL value is `None`, missing or blank has no URL: the
cell is plain text and the row is not clickable (#3895).

A column given as a bare name is the column with that key and label: `columns=["claim_number",
"status"]` draws the same table as `[{"key": "claim_number", "label": "claim_number"}, {"key":
"status", "label": "status"}]`, on both engines (#3895). Any scalar column (text, a number,
`None`) is read the same way, as its text; that text is plain even when marked safe, so a header
with markup uses the dict form's `label`. A column given as an object or a namedtuple is read for
its `key`, `label`, `width` (and the other column keys) on both engines. A function inside a column
is not supported: both engines ignore it, as if that key were absent, and log one warning naming
the column; compute the value into the row instead.

Rows are dicts, model instances or other objects, the same on both engines (#3895). A model
instance is read as djust serialises it, so the exposure floor applies: a field the model excludes
(`password`, `djust_exclude_fields`, a field outside `djust_serializable_fields`) is an empty
cell. A model's `@property` values are part of what djust serialises, so a property column shows
its value; a model's methods are not called. Another object is read for the column keys as
attributes, and a zero-argument method is called as Django's templates call it (one marked
`alters_data` is not); a name starting with `_` is never read. A cell value you marked safe
(`mark_safe`, `format_html`) keeps its markup in the cell, before and after an event, and a plain
string or a lazy translation string is escaped. Two other values are honoured only by the first
render, under Django's engine, and escaped after an event: a lazy value that resolves to a
marked-safe string, and a `str` subclass with an `__html__` method (`markupsafe.Markup`); call
`mark_safe` on markup that must survive an event. A URL (`row_url`, `link`) is checked and
escaped whatever it is marked. `NaN` and the infinities are written as `nan` / `inf` and are never a link.

**Accessibility**: row-clickable `<tr>`s are focusable (`tabindex="0"`),
announce as buttons (`role="button"`), and activate on Enter or Space.
Screen reader users get the same affordance as mouse / touch users.

**CSP-strict friendly**: no inline event handlers, no `eval`, no nonce
plumbing required. Both options work under
`Content-Security-Policy: script-src 'self'` once the component JS
module is served as a static asset (no `'unsafe-inline'`).

**Composition with `selectable=True`**: per-row checkbox cells are
`<input>` elements, which are in the nested-control guard's protected
list. Clicking the checkbox fires the existing `select_event` and does
**not** also fire row navigation.

**Composition with cell-level link columns (#1110)**: cell `<a>` tags
also "win" — clicking a cell link follows the link without firing the
row event.

**Static-URL safety**: Option A's `data-href` value is regex-validated
(`/^(https?:|\/|\.)/`) before navigation, so a hostile `javascript:`
URI cannot execute even if it sneaks into the row dict. Always prefer
URLs computed from `reverse()` in your view; never assign
user-controlled strings to `row_url` data.

### Customization

All components use CSS custom properties. Override them to match any theme:

```css
:root {
  --dj-primary: #6366f1;
  --dj-success: #22c55e;
  --dj-warning: #eab308;
  --dj-danger: #ef4444;
  --dj-text: #e2e8f0;
  --dj-bg: #0f172a;
  --dj-bg-subtle: #1e293b;
  --dj-border: rgba(99, 102, 241, 0.15);
  --dj-radius: 8px;
}
```

This is what makes them style-agnostic: change the variables, and every component adapts. Works standalone or with `djust.theming` for full design system support.

#### Styles for the `Alert`, `Progress` and `Avatar` classes

The `djust.components` classes `Alert`, `Progress` and `Avatar` are styled in
the same `djust_components/components.css`, on the theme's tokens. Each reads
its own custom properties first, so you can restyle one component without
touching the theme:

| Class (`from djust.components import …`) | Classes it renders | Custom properties it reads |
| --- | --- | --- |
| `Alert` | `dj-alert`, `dj-alert-<variant>`, `dj-alert-dismissible`, `dj-alert-icon`, `dj-alert-message`, `dj-alert-dismiss` | `--dj-alert-{bg,fg,border,radius,padding}`, `--dj-alert-<variant>-{bg,fg,border}` |
| `Progress` | `dj-progress`, `dj-progress-<variant>`, `dj-progress-<size>`, `dj-progress-label`, `dj-progress-track`, `dj-progress-bar`, `dj-progress-w-<0..100>`, `dj-progress-value` | `--dj-progress-{bg,bar-bg,radius,height}`, `--dj-progress-<variant>-bg` |
| `Avatar` | `dj-avatar`, `dj-avatar-<size>`, `dj-avatar-img`, `dj-avatar-initials`, `dj-avatar-status`, `dj-avatar-status-<status>` | `--dj-avatar-size`, set on the avatar element itself (its size class sets the property there, so a value on a parent has no effect) |

The `{% theme_alert %}` / `{% theme_progress %}` / `{% theme_avatar %}` tags
from `djust.theming` render the same components with the theming package's
own class names.

### URLs in component attributes

What a built-in component prints into a URL attribute (`<a href>`, `<form action>`, `<img src>`, `srcset`, a poster) is decided by one rule, an allowlist, in both libraries: `djust_components` (the template tags in both rendering engines, the Python tag under Django's engine and the native handler under `DjustTemplateBackend`, and the class-based components) and `djust_theming` (the `theme_*` tags and pages).

| the value | what is printed |
| --- | --- |
| relative (`/x`, `../x`, `#frag`, `?q=1`), `http`, `https`, `ftp`, `ftps`, `mailto`, `tel`, `//host/x` | the value, HTML-escaped |
| any other scheme: `javascript:`, `vbscript:`, `data:text/html`, `blob:`, `file:`, custom schemes, including the case-folded, whitespace/control-character-obfuscated forms (`JaVa<TAB>Script:`) | `#` |
| `data:image/...` | kept, but only on an image source (`<img src>`, a `srcset` candidate) |
| a `mark_safe` value (also a lazy one, or any `str` with `__html__`) | **no exemption, anywhere** (#3898): the marker means "no HTML escaping needed" in a text slot, not "navigable", so a marked-safe URL is checked and escaped like any other string, in the template tags (data and the tag's own keyword), the class-based components, the native handlers and `djust_theming` (an already-escaped `&amp;` becomes `&amp;amp;`; pass the plain URL). The same holds for an ITEM value (an entry of a list of items, an item dict) that lands in an attribute, in every class-based component and in the list parameters of the template tags the sweep derives (#3904: 43 tag parameters and the choice values of `dj_form`, each pinned by a test cell, over the `djust_components` and `djust_theming` tag libraries; a library the sweep does not cover is not claimed; the static hunt over the tag modules is the structural check and the run-time derivation the second net); a scalar argument (a tag's own keyword, a constructor argument) is escaped in every attribute too (#4009: every tag of the swept libraries on both engines, every component class and every `Rust*` component, one argument at a time). Text slots keep their markup. The one exception, on purpose: the literal no-op hrefs `javascript:void(0)` and `javascript:;` (exact text after `strip` and case-folding, nothing appended, in an `href` only, never an image source) are accepted marked or not, so a dropdown toggle needs no `mark_safe`. |

An entity or percent escape inside the scheme (`jav&#x61;script:`, `javascript%3A`) is printed as literal text, which a browser reads as a relative URL, not as a script URL. A `srcset` is a comma-separated list, so each candidate URL is checked as an image source; candidates are split exactly as the HTML specification's "parse a srcset attribute" splits them (parentheses in a descriptor do not nest, and only ASCII whitespace separates).

The implementation is `djust.components.utils.data_url_attr` (one URL: `url_attr` that never honours the marker), `safe_url` (navigation sinks, no `data:` images) and `srcset_attr(..., honor_safe=False)`. A new component that prints a caller-supplied URL must use one of them; a test fails on any call that leaves `honor_safe` at its default. An item value that lands in an attribute is written with `attr_text` (the exact text, escaped once), never with `conditional_escape`, which writes a marked-safe value as it is. A template that prints an item in an attribute uses `|force_escape` for the same reason. The three templates that do (`djust_components/toast.html`, `djust_theming/components/select.html` and `radio.html`) carry that protection themselves: a per-theme override (`djust_theming/themes/<theme>/components/<name>.html`) or a project copy of one of them that was made from the old template does not, and must add `|force_escape` to the attribute values it prints from an item. None of the overrides shipped in the package (`button`, `card`, `tabs`) is one of the three. The class-based claim is tested, not assumed: the sweep fails any (class, parameter) pair that no rendered cell got through, and states the few it cannot reach (parameters that only take numbers, a queryset or a fixed list of words) and the item keys it had to leave out or turn into numbers.

**`djust_theming` (`theme_*` tags and pages) uses the same allowlist.** It used to keep a denylist of its own (`javascript:`, `vbscript:`, `data:`, `livescript:`, `mhtml:`), which let every scheme it did not name through: `blob:`, `file:`, `view-source:`, `jar:`, `intent:`, `feed:`, `ws:`, `git:`, `ms-word:` and custom application schemes. It now asks `djust.components.utils.url_allowed`, the decision `safe_url` makes, so a scheme added to (or refused by) the components list changes theming with it. `url_allowed` only judges the scheme; the escaping is the caller's, and theming escapes through its templates (see `mark_safe` below). What a rejected scheme does depends on the sink:

| theming sink | a scheme the allowlist rejects |
| --- | --- |
| data-derived: nav, sidebar and breadcrumb items, `url_pattern`, an avatar `src`, a page's `action` and links | `#`; the rest of the component renders as before. An avatar `src` may also be an inline `data:image/...` URI |
| developer-supplied literals: `{% theme_button href=... %}`, and `href` / `src` / `action` / `formaction` passed through `**attrs` | a script scheme (`javascript:`, `vbscript:`, `data:`, `livescript:`, `mhtml:`, in any spelling a browser reads as that scheme) raises `ValueError`, as it always has; any other rejected scheme renders `#` and logs a warning that names the parameter (these sinks rendered such a URL before, and `href=record.url` is data, so it must not become a 500) |
| a `mark_safe` value, in any theming sink | no exemption: it is made plain text before the template prints it, so it is judged and escaped like any other string, as `safe_url` does (an already-escaped `&amp;` prints as `&amp;amp;`) |

**Consequence for theme authors:** a link whose scheme is not on the list above no longer renders as written in a `theme_*` tag or page. That includes `sms:`, `geo:`, `webcal:` and app deep links such as `myapp://record/42`; they were passed through before and are now `#`. The allowlist is deliberately not widened for theming. To link to one, write the `<a>` in your own template: the rule decides what the framework's own tags print, not what your templates print.

`make template-library-url-sweep` (see [the template backend reference](../../TEMPLATE_BACKEND.md)) drives script and other non-navigation schemes (`javascript:`, `livescript:`, `blob:`, `file:`, custom schemes, ...) through every parameter of every tag, in both libraries, and every driveable class component, and `python/tests/test_url_scheme_sweep_3665.py` fails a PR that adds a sink without the check, because it derives the tags, parameters and classes from the code. It does not drive the descriptor components (their markup is the caller's template) or the gallery pages. `python/tests/test_theming_url_allowlist_3677.py` pins the set of theming sinks, so a new one is a visible decision.

**`data-*` attributes are yours, and printed as given.** A component's `data=` mapping (`Button(data={"url": u})`, `Card(data=...)`) and a `data-*` name passed through a `theme_*` tag (`data_url=u`) print the value you gave them, HTML-escaped and nothing else: the framework does not judge a URL in a `data-*` attribute, because no djust script navigates on one and the name is yours. If your own script reads such a value and navigates to it (`location = el.dataset.url`, `window.open(el.dataset.href)`), validate it in that script first (allow `http:` / `https:` / a relative path, refuse anything else), or pass the URL through a parameter the framework judges (`href=`). The URL sweep records these as decided (`KNOWN_AUTHOR_NAMED` and `UNJUDGED_PASSTHROUGH` in `scripts/lib/template_library_parity/url_sweep.py`), so `make template-library-url-sweep` exits 1 only for a hole nobody has decided.

## djust-theming

`djust.theming` is a production-ready theming system inspired by shadcn/ui, shipped in core. It provides CSS custom properties-based theming with light/dark mode, 12 design systems × 68 color presets, and reactive theme switching via djust LiveViews.

### Installation

```bash
pip install "djust[theming]"
```

```python
# settings.py
INSTALLED_APPS = [
    "djust.theming",
    # ...
]

TEMPLATES = [{
    "OPTIONS": {
        "context_processors": [
            "djust.theming.context_processors.theme_context",
        ],
    },
}]

# Choose a design system + color preset
LIVEVIEW_CONFIG = {
    "theme": {
        "theme": "material",       # Design system (12 options)
        "preset": "blue",          # Color preset (68 options)
        "default_mode": "system",  # light, dark, or system
    }
}
```

### Design Systems + Color Presets

Mix any design system with any color preset (12 design systems × 68 color presets):

**Design systems** control typography, spacing, radius, shadows, and animations:
Material, iOS, Fluent, Minimalist, Playful, Corporate, Retro, Elegant, Neo-Brutalist, Organic, Dense, djust

**Color presets** control the palette. A few of the 68: Default, Shadcn, Blue, Green, Purple, Orange, Rose, Cyberpunk, Forest, Nord, Dracula, Ocean Deep, Sunrise. Run `python manage.py djust_theme list-presets` for the full list.

```python
# Material Design + Cyberpunk colors
LIVEVIEW_CONFIG = {"theme": {"theme": "material", "preset": "cyberpunk"}}

# iOS + Forest green palette
LIVEVIEW_CONFIG = {"theme": {"theme": "ios", "preset": "forest"}}
```

### Template Integration

```html
{% load theme_tags static %}
<!DOCTYPE html>
<html>
<head>
    {% theme_head link_css=True %}
    <link href="{% static 'djust_theming/css/scaffold.css' %}" rel="stylesheet">
</head>
<body>
    {% theme_switcher %}          {# Full theme switcher UI #}
    {% theme_mode_toggle %}       {# Light/dark toggle #}
    {% theme_preset_selector %}   {# Preset picker #}

    <div class="card">
        <div class="card-header">Dashboard</div>
        <div class="card-body">
            <button class="btn btn-primary">Get Started</button>
        </div>
    </div>
</body>
</html>
```

The `{% theme_X %}` tags above work in **both** template engines — Django's
and djust's Rust engine (the one that renders LiveView templates). They are
also available as context-string variables (`{{ theme_head }}`,
`{{ theme_switcher }}`, `{{ theme_panel }}`, `{{ theme_mode_toggle }}`,
`{{ theme_preset_selector }}`) for the default-args case. Prefer the
`{{ ... }}` form when a tag appears multiple times on a page (it renders
once per request); use the `{% theme_X %}` tag form when you need
customization-with-args, e.g. `{% theme_panel show_packs=False %}` or
`{% theme_preset_selector layout="grid" %}`.

The processor is cheap on a page that does not use them. The five HTML
variables render **on first read**, so a JSON view, a redirect, the admin or a
page that uses only the `{% theme_X %}` tags pays for none of them. The settings
variables (`theme_preset`, `theme_mode`, `theme_resolved_mode`, `theme_pack`,
`theme_presets`, `components_gallery_url`) are plain values computed up front.
A template that reads an HTML variable gets the same text it always did.

`theme_presets` is about 12 KB of dicts, and djust copies every JSON-serialisable
context-processor value into a LiveView's stored state, so it used to be stored
in the snapshot of every view in an app that installs the processor (a
one-counter view stored 12,182 bytes, 11,684 of them this list). It is now a
`RequestScopedList`: a real `list`, so `isinstance(..., list)`, `json.dumps`,
`{{ theme_presets|json_script:"presets" }}`, `len`, indexing, `in` and
`{% for %}` all work in both template engines, but a LiveView sends it to the
renderer without storing it (the same view stores 510 bytes). The one check
that tells it from a plain list is `type(theme_presets) is list`. A processor of
your own can opt a large, request-derived list out of the stored state the same
way: return `RequestScopedList(items)` from `djust.request_scoped` (public API). A plain list
from your processor is stored as before.

The HTML variables are not `str` instances: they are lazy trusted-HTML objects
(`isinstance(theme_head, str)` is `False`). `{{ ... }}`, `|safe`, `|length`,
`|default`, `|slice`, `{% if theme_head %}`, `==` against a string and
`str(...)` all work, and each of them renders the chunk. Code that needs a real
`str` should call `str(...)`. Each chunk is built for its own request and held
on that request, so a CSP nonce or a user's preset never reaches another
request.

What a chunk is not, because it is not a `str`:

- Python that needs a real `str` raises `TypeError` on it: `"".join(...)`,
  `sorted(...)` / `<`, `chunk * 2`, `re.search(...)`, `"x".startswith(chunk)`,
  `"x".replace(chunk, ...)`, `os.fspath(...)`, `textwrap.dedent(...)` and plain
  `json.dumps(...)`. Call `str(chunk)` first. Django's own JSON encoder
  (`|json_script`, `JsonResponse`) accepts it.
- The `|pluralize`, `|divisibleby` and `|get_digit` filters see a non-`str`
  value and answer differently from a string; no template should apply them to
  theme HTML. `mark_safe(chunk)`, `escape(chunk)` and `strip_tags(chunk)` return
  lazy proxies with the same text.
- Reading any attribute that does not start with an underscore (`hasattr`,
  `.strip()`, a debug toolbar listing the context) renders the chunk.
- `copy.copy` and `copy.deepcopy` return the same chunk. Pickling an
  unevaluated chunk renders it and stores the text as a plain `SafeString`.
- The `theme_panel`, `theme_mode_toggle` and `theme_preset_selector` chunks
  keep the old trust rule: if the tag returns a plain `str` (a tag you
  shadowed), it is escaped when the chunk renders, so `|safe` and
  `{% autoescape off %}` cannot un-escape it. `theme_head` and `theme_switcher`
  were always trusted.

### Component tags: bindings, attributes, selects and alerts

The component tags in `{% load theme_components %}` pass extra keyword arguments
through to the element they render, so a themed control can carry a djust
binding. Names are written with underscores and emitted with hyphens
(`dj_click` becomes `dj-click`, `dj_value_id` becomes `dj-value-id`, `data_*` and
`aria_*` likewise). Each value is escaped. `True` emits a bare attribute and
`False` / `None` emit nothing. A name that is not a plain attribute identifier
raises `ValueError`, and so does any `on*` event-handler attribute: use a `dj-*`
binding instead (`theme_button` keeps its documented `onclick=`).

```html
{% load theme_components %}

{# An event button #}
{% theme_button "Advance" dj_click="advance" dj_value_id=item.id name="go" %}

{# A link styled as a button: href= renders <a class="btn ...">, not <button> #}
{% theme_button "Open record" href=record.url variant="secondary" %}

{# A select that opens on the stored choice and reports changes #}
{% theme_select "category" options=categories value=doc.category dj_change="set_category" %}

{# A field that repeats on a page needs ids that differ from its name #}
{% theme_input "note" id=row.note_id label="Note" %}

{# A persistent banner: info variant, polite role="status" #}
{% theme_alert "Viewing the record as of 2026-01-01" variant="info" %}
```

- `theme_button`: `href=` renders an `<a>`; `element="a"` or `"button"` chooses
  explicitly (`href=` with `element="button"` raises). On an `<a>`, `type=`
  raises and `disabled=True` renders `aria-disabled="true" tabindex="-1"` with no
  `href`. A project-level `components/button.html` must render `{{ extra_attrs }}`,
  `{{ href }}` and branch on `tag` to honour these; `djust_theme check-compat`
  warns about one that does not. `javascript:`,
  `vbscript:` and `data:` URLs are refused for `href`, `src`, `action` and
  `formaction`.
- `theme_select`: `value=` marks the option whose `value` equals it (compared
  as strings, so `3` matches `"3"`; a list `value=` on a `multiple` select
  selects every match) as `selected`; an option dict's own
  `"selected"` still works, and the placeholder is selected only when nothing
  else is. `dj_change`, `aria_*` and the other extra keywords land on the
  `<select>`.
- `theme_input`, `theme_select`, `theme_textarea`: `id=` sets the control's id
  and the label's `for`. It defaults to `name`.
- `theme_alert`: variants are `default`, `info`, `success`, `warning` and
  `destructive`. `role=` is `alert` (assertive), `status` (polite) or `log`; it
  defaults to `alert` for `warning` and `destructive` and `status` for the rest.

### Container components: inline and block forms

A card, an alert, a modal, a dropdown, a tooltip and a nav group are containers.
Each has two spellings, and both are supported:

```html
{% load theme_components %}

{# Inline: the body is an argument; a value from the view renders as text #}
{% theme_card title="Welcome" body=welcome_text %}

{# Block: the body sits between the tags, so it can hold other template tags #}
{% theme_card_block title="Welcome" %}
    <p>{{ summary }}</p>
    {% for action in actions %}
        {% theme_button action.label dj_click=action.event %}
    {% endfor %}
{% end_theme_card_block %}

{% theme_alert_block variant="warning" title="Heads up" %}
    {{ count }} records need review. <a href="{{ url }}">Open them</a>.
{% end_theme_alert_block %}
```

The convention is the same for every container: the block form is the inline
tag's name plus `_block`, and it closes with `{% end_<name>_block %}`.

| Inline tag | Block form | The block fills |
| --- | --- | --- |
| `theme_card` | `theme_card_block` … `end_theme_card_block` | the card body |
| `theme_alert` | `theme_alert_block` … `end_theme_alert_block` | the message |
| `theme_modal` | `theme_modal_block` … `end_theme_modal_block` | the modal body |
| `theme_dropdown` | `theme_dropdown_block` … `end_theme_dropdown_block` | the menu |
| `theme_tooltip` | `theme_tooltip_block` … `end_theme_tooltip_block` | the wrapped content |
| `theme_nav_group` | `theme_nav_group_block` … `end_theme_nav_group_block` | the group's items |

A block form takes the inline tag's arguments except the one the block fills
(`{% theme_alert_block %}` has no `message`, `{% theme_card_block %}` no `body`).
Passing that argument, or its `slot_*` spelling, as well is a
`TemplateSyntaxError` rather than a body that silently wins or loses.
Positional arguments bind as they do inline, with one exception: `theme_alert`'s
first positional argument is the message, which the block fills, so
`{% theme_alert_block "Heads up" %}` is refused. Pass `title="Heads up"`. The
block forms render in place and do not support `as <variable>`. The block form
renders the same component template as the inline form, theme overrides
included, so the two cannot drift apart.

When to use which:

- Use the **inline** form for a short string or a value from your view
  (`{% theme_alert "Saved" variant="success" %}`).
- Use the **block** form when the body holds markup or other template tags. The
  body is rendered by Django's template engine in your template's context, so
  `{{ variable }}` inside it is autoescaped like anywhere else.

Inline arguments are escaped like `{{ variable }}`: a plain string passed to
`body=`, `title=`, a `slot_*` argument, or a `theme_tabs` dict's `label` and
`content` renders as text. Markup you build yourself in Python has to say so:
use `format_html` when it interpolates values, or `mark_safe` for a constant,
and never mark user data safe. A string literal written in the template
(`slot_content="<button>…</button>"`) is your own markup and is not escaped,
the same as in any Django tag. The block form is usually simpler than
building HTML in Python.

Both forms work in LiveView templates (the Rust engine) as well as in Django
templates, inside `dj-root`, in `{% for %}` and `{% if %}`, nested, and in a
template that `{% extends %}` a base. Leading and trailing whitespace of a block
body is trimmed (so a `<pre>` body should put its content inside the `<pre>`).
`{% theme_card %}…{% end_theme_card %}` is not valid: the inline tag has no
closing tag, and `end_theme_card` raises an error that points to
`theme_card_block`.

Not covered: `theme_tabs` takes a list of `{label, content}` dicts (wrap tab
markup in `format_html` or `mark_safe`) and
`theme_table`, `theme_nav` and `theme_sidebar_nav` take data, not a body, so a
block form has nothing to wrap; `theme_toast`, `theme_badge` and `theme_button`
take a short label rather than a container body.

### Limiting the preset picker

`{% theme_preset_selector presets="legal,medical,default" %}` lists only those
presets, in that order (a list works too). To limit every picker on the site,
set `LIVEVIEW_CONFIG["theme"]["selectable_presets"]` to the same names; the tag
argument wins over the setting, and `presets=""` means no limit. A name that is
not a registered preset in the tag argument raises `ValueError`. The setting is
read on every request, so a bad value never raises there: unknown names are
dropped with one logged warning (all presets are listed when none is usable) and
`manage.py check` reports it as `djust_theming.W003`.

### Content-Security-Policy

`{% theme_head %}` carries `nonce="..."` on its inline anti-flash `<script>` and
on its inline `<style>` blocks when it has one, and so do `{% theme_css %}` and
`{% theme_framework_overrides %}`. The nonce is `request.csp_nonce`
automatically when django-csp sets it, or pass it yourself with
`{% theme_head nonce=request.csp_nonce %}`; `nonce=""` turns it off. The
`{{ theme_head }}` variable (context processor) and `ThemeMixin.theme_head` take
it from the request too. Without a
nonce the output is unchanged. The same nonce is handed to `theme.js`, which puts
it on the `<style>` it creates when a preset is switched without a reload, so
live switching also works under a policy without `'unsafe-inline'`. The deferred
stylesheet (`critical_css`) is swapped in by a small script carrying the same
nonce, not by an inline `onload` handler, so it applies under a strict policy too.

The component tags emit no inline event handlers and no inline scripts:
`{% theme_toggle %}`, `{% rich_select %}`, `{% combobox %}`, `{% copy_button %}`,
`{% popover %}`, `{% popconfirm %}`, `{% collapsible %}`, `{% context_menu %}`,
`{% file_dropzone %}`, `{% kanban_board %}`, `{% rich_text_editor %}`,
`{% multi_select %}`, `{% split_pane %}` and `{% code_block %}`'s copy button get
their behaviour from delegated listeners in the djust client bundle.
`{% code_block %}` highlights through the static
`djust_components/code-block-highlight.js` (a `<script src>`, allowed by
`script-src 'self'`), and `{% tutorial_bubble %}`'s Skip/Close buttons are
handled by the client as well. The one exception is the `Button` component's
`onclick=` argument, an inline handler you pass yourself. Also,
`{% theme_toggle %}`'s buttons carry `data-theme-mode`, so `theme.js` (or the
client bundle when `theme.js` is absent) switches the mode and stores it under
`djust-theme-mode`. `djust_components/theme-toggle.js` is no longer needed.

### Keyboard, dialogs and form-field ARIA

**Menus.** `{% dropdown_menu %}` follows the WAI-ARIA menu pattern, like
`{% dropdown %}`. ArrowDown / ArrowUp on the trigger focus the first / last
item, and arrows move between `menuitem`, `menuitemradio` and `menuitemcheckbox`
items, wrapping and skipping disabled ones. Home / End jump to the ends, a
letter moves to the next item starting with it, and Escape sends the trigger's
`toggle_event` and returns focus to the trigger.

**Native dialog.** `{% modal native=True %}` renders a `<dialog>` that the client
opens with `showModal()`, instead of the positioned `<div>`. That gives it the
browser's top layer, an inert page behind it, and native Escape. When the
browser closes it (Escape, or a click on the backdrop), `close_event` is sent to
the server, so `open` stays in step. The focus trap and return focus to the
opener work as for the default modal. The default (`native=False`) markup is
unchanged. An open native dialog stays open across a full-page update
(`request_full_render()`, a restore or a recovery): the client keeps `open` on a
`<dialog dj-dialog="open">` while the server still renders it open (#4286).

Both forms take `role="alertdialog"` for a dialog that needs an answer (the
default is `dialog`). `description="..."` renders a description paragraph that
`aria-describedby` names, and `describedby=` adds ids of your own.
`close_button=False` omits the × button. On the `<div>` modal, mark your own
closing control `data-dj-close` to keep Escape-to-close. `heading_level=2`
(2–6, default 3) sets the title's heading element. For a description built in the
template, put a `{% modal_description %}` block in the body. The modal gives it
the description id and names it in `aria-describedby`:

```django
{% modal open=show native=True title="Send request" heading_level=2 %}
  {% modal_description %}Approvers in <strong>{{ team }}</strong> are notified.{% endmodal_description %}
  ...
{% endmodal %}
```

```django
{% modal open=show_request native=True title="Request access" close_event="close_request" %}
  ...
{% endmodal %}
```

**Form fields.** `{% combobox %}` and `{% rich_select %}` take `error=`,
`helper=`, `describedby=` and `invalid=`. The help text and error get stable ids
that the control's `aria-describedby` names, and an error (or `invalid=True`) sets
`aria-invalid="true"`. Pass `field=form.city` (a Django bound field) to take
the name, label, value, first error and help text from the form field instead:

```django
{% combobox field=form.city options=cities %}
{% rich_select field=form.status options=statuses describedby="status-note" %}
```

Both submit the selected option's value from a hidden input named after the
field, so a Django form validates the key rather than the visible text. The
combobox's visible text input has no `name`. Typed text that exactly matches an
option label picks that option; other text is discarded when the input loses
focus, unless the combobox has `allow_free_text=True`, in which case the text is
the value. With `field=`, the ids derive from the field's `auto_id`, form prefix
included, like Django's own widgets, so two forms rendering the same field on
one page don't collide. Pass `id=` to set them yourself.

Picking an option sends the field's name as `field` (as other form inputs do)
when the component is a form field (`field=`) or its `event` is
`validate_field`, so `FormMixin.validate_field` validates that field. The
combobox only searches on the server when you give it `search_event=`; without
one, typing filters the given options in the browser, so a plain Django form
needs no search handler.

The combobox follows the WAI-ARIA combobox keyboard pattern. ArrowDown / ArrowUp
move `aria-activedescendant` through the visible options, wrapping. Enter commits
the active option, or a typed label that exactly matches an option, the same way a
mouse pick does: the value event goes to the server, and the form isn't submitted.
An exact typed label also commits when the input loses focus, without pulling
focus back: one Tab moves on, and the list is unfiltered the next time it opens.
Escape closes the list and restores the chosen label. After a pick, focus stays
on the input, and the list stays closed until the next keystroke.

While its list is open, Escape belongs to the combobox alone. Inside a
`{% modal %}` (native `<dialog>` or not) or a `{% sheet %}`, the first Escape
closes only the list; the dialog's own Escape, the modal's keyboard handling and
app-level bindings such as `dj-window-keydown.escape` don't see it. A second
Escape, with the list closed, closes the dialog as before.

### Layouts under a LiveView base template

The layouts in `djust_theming/layouts/` expose blocks a LiveView page needs, and
render exactly what they did before while those blocks are not overridden:

| Block | Where | Use |
| --- | --- | --- |
| `body_attrs` | the `<body>` tag, after `class` | `{% block body_attrs %} dj-hook="Shell"{% endblock %}` (include the leading space) |
| `client_config` | `<head>`, before `{% theme_head %}` | `{% load live_tags %}{% djust_client_config %}` |
| `sidebar_topbar_main`, `sidebar_main`, `topbar_main`, `centered_main` | the layout's whole `<main>` element | supply your own `<main dj-root>` so there is only one |

### Nav items outside `dj-root`

`{% theme_nav_item "Inbox" "/inbox/" %}` works out whether it is active from
`request.path` when it renders: an exact match for `/`, a path prefix for
anything else. That is right for the first paint and without JavaScript, but a
nav that sits outside the swapped `dj-root` (the `sidebar_topbar` layout, or an
app that supplies its own `<main dj-root>` through the layout's `*_main` blocks)
is never re-rendered by `dj-navigate`, so on its own the highlight would stay on
the page you left.

The tag therefore stamps `data-dj-nav="/inbox/"` on every link whose state it
detected, and `components.js` (loaded by `{% theme_head %}`) recomputes it with
the same rule, by toggling the `active` class and `aria-current="page"` the
template already renders. It runs whenever the client's rendered pathname moves
(`live_redirect`, `live_patch` to a new path, an auto-navigate click), which the
client announces with a `djust:path-changed` event on `document`
(`detail.pathname`, `detail.search`), and on back/forward. It runs on LiveView
pages too. Nothing to configure and no server round trip.

- The rule: `/` is active only on `/`; any other url is active on its own path
  and what is under it, on a path-segment boundary, with or without a trailing
  slash (`/docs` is active on `/docs`, `/docs/` and `/docs/intro/`, not on
  `/docs-old/`). Both sides are percent-decoded, so `/caf%C3%A9/` and `/café/`
  agree.
- A link rendered with an explicit `active=True` or `active=False` is the app's
  decision: it carries no marker and the client never touches it.
- A `url` that is not a plain path (`https://...`, `//...`, or one with a `?` or
  `#`) carries no marker either, and is never auto-active.
- The match is per link, as on the server: with `/admin/` and `/admin/users/`
  both in the nav, both are active on `/admin/users/`. Pass `active=` yourself
  if you want only the longest match highlighted.
- `dj-navigate`'s own `aria-current` sync (exact path match) skips a link that
  carries `data-dj-nav` once `components.js` is loaded, so the two never
  disagree about a prefix-active link. With `{% theme_head include_js=False %}`
  `components.js` is not loaded, so the exact-match sync stays the only client
  step, and a prefix-active link loses its `aria-current` after the first
  client render; load `components.js` yourself or pass `active=` to opt out.

`{% theme_nav_group %}`, `{% theme_nav %}` and `{% theme_sidebar_nav %}` take
`active` per item from your data, so they are yours to keep current.

### Reactive Theme Switching with LiveView

```python
from djust import LiveView
from djust.theming import ThemeMixin

class DashboardView(ThemeMixin, LiveView):
    template_name = "dashboard.html"

    def mount(self, request, **kwargs):
        super().mount(request, **kwargs)
        # theme_head, theme_css, theme_switcher, theme_presets, theme_preset
        # and theme_mode are available in the template context
```

Theme changes happen instantly over WebSocket -- no page reload.

`theme_preset`, `theme_mode` and `theme_resolved_mode` are ordinary attributes
of the view: a few bytes each, and a template that branches on them re-renders
when they change. `theme_head`, `theme_css`, `theme_switcher` and
`theme_presets` are **not** attributes: together they are about 80 KB, and every
public attribute is stored in the view's state. The mixin supplies them to the
template lazily, next to the context processors' output, so they render when a
template reads them, are never stored, and cost nothing on a page that prints
only the `{% theme_head %}` tag. `view.theme_head` (and the other three) still
works in Python: it renders on each read and caches nothing. Assigning one in a
subclass (`self.theme_head = ...`) still takes precedence, and, like any
assignment, makes it state. The mixin does not need `theme_context` in
`context_processors`; when both are present, the mixin's values win, as they did
when they were attributes. This holds for a view that skipped `mount()` as well
(a reconnect that restores state, a restored sticky child): the values resolve
their manager from the request.

An application that overrode `_setup_theme_context()` to keep the rendered
HTML out of the context no longer needs to: unread values are never rendered.
To read the current theme in Python, call `self.get_theme_state()`. It returns
the `ThemeState` (`.mode` is `light`, `dark` or `system`; `.resolved_mode` is
`light` or `dark`; `.preset`, `.theme`, `.pack`, `.layout`), and works on a
restored view that did not run `mount()`. It replaces reading
`self._theme_state`.

What changed for code that reached the old attributes through the context:

- `get_context_data()` no longer returns `theme_head`, `theme_css`,
  `theme_switcher` or `theme_presets`. A subclass that read
  `ctx["theme_head"]` there must read `self.theme_head` instead. The names are
  supplied when the template is rendered, from the view's request; a view with no
  request renders them empty (every framework path sets one, a view driven by
  hand in a test may not).
- `theme_presets_count` is still available to templates, as before. In the
  template and in `view.theme_presets`, `theme_presets` is a real `list`
  (`json_script` and `json.dumps` work, #3631).
- After `set_theme_mode`, `set_theme_preset`, `toggle_theme_mode` or
  `cycle_theme_preset` the next render re-sends all four, so a `dj-root` template
  that reads `{{ theme_head|length }}` or the switcher shows the new theme.

A page that only uses the `{% theme_head %}` and `{% theme_switcher %}` tags
needs none of this, and a plain `LiveView` does not need `ThemeMixin` for the
tags.

### shadcn/ui Compatibility

Import themes from [themes.shadcn.com](https://themes.shadcn.com) or export djust presets to share:

```bash
python manage.py djust_theme shadcn-import my-theme.json
python manage.py djust_theme shadcn-export --preset blue --output blue-theme.json
```

### Tailwind Integration

```bash
python manage.py djust_theme tailwind-config --preset blue --output tailwind.config.js
```

Then use theme colors in Tailwind classes:

```html
<button class="bg-primary text-primary-foreground hover:bg-primary/90 px-4 py-2 rounded-md">
  Primary Button
</button>
```

### Cross-project cookie isolation (`cookie_namespace`)

If you run two or more djust projects on the same domain (e.g.
`localhost:8001`, `localhost:8002`, etc.), browsers scope cookies by domain
only — *not* by port. Without isolation, the four theming cookies
(`djust_theme`, `djust_theme_preset`, `djust_theme_pack`,
`djust_theme_layout`) leak across projects, so picking the "Cyberpunk" pack
in project A pins it for project B too.

For sites without a user-facing theme switcher, the simpler fix is
`enable_client_override: False` (introduced in v0.8.2 / #1013), which makes
the server ignore client cookies entirely.

For sites *with* a user-facing switcher — where cookie writes must stay on —
set a per-project namespace:

```python
LIVEVIEW_CONFIG = {
    "theme": {
        "cookie_namespace": "djust_org",   # any unique-per-project string
    },
}
```

When set, theming cookies are read and written under
`<ns>_djust_theme`, `<ns>_djust_theme_preset`, `<ns>_djust_theme_pack`, and
`<ns>_djust_theme_layout`, so each project gets its own slot in the shared
cookie jar.

The read path tries the namespaced cookie first and falls back to the legacy
unprefixed cookie whenever the namespaced one is absent (until the next theme
write creates it) — users keep their existing theme choice. After the user clicks the switcher (or any other path
that calls `setPreset` / `setPack` / `setTheme` / `setLayout`), only the
namespaced cookie is written.

When `cookie_namespace` is unset (default), the unprefixed names are used —
existing deployments don't lose their theme on upgrade.

## Choosing a Styling Approach

| Approach                                 | When to Use                                                                                                                           |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| **`djust.components` tags + `djust.theming`** | New projects. Style-agnostic, CSS custom properties, 12 design systems × 68 color presets, shadcn/ui compatible. **Recommended.** |
| **`djust.theming` alone**                | You want the design system and theme switching but prefer to write your own component HTML.                                           |
| **`djust.components` tags alone**        | You want pre-built template tags but will define your own `--dj-*` CSS variables.                                                     |
| **Python component classes**             | You need Rust-accelerated rendering for high-frequency components (100+ per page), or need programmatic component creation in Python. |
| **Plain HTML**                           | You want full control. Use `dj-click`, `dj-submit` etc. directly on your own markup. djust has zero opinions on your HTML structure.  |

## Function Components (v0.5.0+)

For the ~80% of UI pieces that are stateless — buttons, cards, badges, icons, alert boxes — function components close the gap between raw HTML and a full `LiveComponent`. They are plain Python functions registered via the `@component` decorator and invokable from templates with `{% call %}` or `{% component %}`.

```python
from djust import component, Assign

@component
def badge(assigns):
    variant = assigns.get("variant", "default")
    return f'<span class="badge bg-{variant}">{assigns["children"]}</span>'

@component(
    name="primary_button",
    assigns=[
        Assign("label", type=str, required=True),
        Assign("size", type=str, default="md", values=["sm", "md", "lg"]),
    ],
)
def button(assigns):
    return f'<button class="btn btn-{assigns["size"]}">{assigns["label"]}</button>'
```

Usage in templates:

```django
{% call "badge" variant="primary" %}New{% endcall %}

{% component "primary_button" label="Save" size="lg" %}{% endcomponent %}
```

Both tags are synonyms — pick whichever reads best at the call site. The body of the tag (everything between `{% call %}` / `{% endcall %}`) becomes `assigns["children"]` *and* `assigns["inner_block"]` (Phoenix parity). The body **always** wins over any `children=`/`inner_block=` kwarg passed at the call site — the block body is authoritative.

> **⚠ Escape user-controlled strings.** The examples above f-string-interpolate `variant` / `label` directly into HTML. That's safe when the values come from your own code (literals, enum values), but if a kwarg originates from user input — e.g. `{% call badge variant=user_selected_variant %}` where `user_selected_variant` is a form field — you must escape it. Prefer `html.escape(variant)` or use `format_html(...)` from `django.utils.html`. The function's return value is treated as trusted HTML by the template engine (no auto-escape), which is what makes components expressive — but also means XSS is the component author's responsibility, not the template engine's.

### Declarative Assigns

Declare the expected inputs with `Assign(...)` to get runtime validation, type coercion, and self-documenting components. Available on both `LiveComponent` subclasses (via class attribute) and function components (via `@component(assigns=[...])`).

`assigns` on a `LiveComponent` are validated whenever the class is constructed. `slots` are different: they are enforced only when the class is registered with `@component` and invoked through `{% call %}` / `{% component %}`. A `Card(title=...)` built in `mount()` never has its `required=True` slot checked. When invoked through `{% call %}`, the slot content reaches the instance as `self._slots` / `self._children`, which your `get_context_data()` must expose to the template itself.

```python
from djust import LiveComponent, Assign, Slot

class Card(LiveComponent):
    template_name = "components/card.html"
    assigns = [
        Assign("title", type=str, required=True),
        Assign("variant", type=str, default="default",
               values=["default", "primary", "danger"]),
        Assign("padding", type=int, default=4),   # str "8" -> int 8 auto-coercion
        Assign("dismissable", type=bool, default=False),  # "true"/"yes"/"1" accepted
    ]
    slots = [Slot("inner_block", required=True)]
```

Validation behaviour:

- **Required missing**, **bad coercion**, **value outside `values=[...]`** — all are validation failures.
- **Type coercion** — `str → int`, `str → float`, `str → bool` (case-insensitive `true`/`yes`/`1`/`on`; `false`/`no`/`0`/`off`/empty).
- **Where failures go** — for a `LiveComponent`, any validation failure raises `AssignValidationError` when `settings.DEBUG=True` and logs a warning otherwise (the raw kwargs are kept). For a function component invoked with `{% call %}` / `{% component %}`, any failure raises `RuntimeError("Component '<name>' validation failed: …")` in every mode.
- **Inheritance** — child-class `assigns` extend parent's; same-name entries override.

### Named Slots

Pass multiple named content blocks (with attributes) into a component. Perfect for tables where the parent defines columns, or any layout where content has distinct regions.

```django
{% call "card" %}
  {% slot header label="Dashboard" %}
    <h3>Today's Metrics</h3>
  {% endslot %}
  {% slot footer %}
    <button>Close</button>
  {% endslot %}
  Main body content here.
{% endcall %}
```

Inside the component, slots are available as a dict:

```python
@component
def card(assigns):
    header = assigns["slots"].get("header", [{"content": ""}])[0]["content"]
    footer = assigns["slots"].get("footer", [{"content": ""}])[0]["content"]
    body = assigns["children"]  # Non-slot content
    return f"<div class='card'><header>{header}</header>{body}<footer>{footer}</footer></div>"
```

`assigns["slots"]` is `{name: [slot_dict, ...]}` where each `slot_dict` carries `{"attrs": {...}, "content": "..."}`. Multiple same-name slots collect into a list. If you declare the slot, declare it `Slot("col", multiple=True)`: a declared slot is single by default, and repeating it raises.

```django
{% slot col label="Name" %}{{ row.name }}{% endslot %}
{% slot col label="Email" %}{{ row.email }}{% endslot %}
{% slot col label="Joined" %}{{ row.joined }}{% endslot %}
```

yields `assigns["slots"]["col"]` as a 3-element list. The inline tag `{% render_slot slots.col.0 %}` emits the content of a slot at a given path — useful when you need to reference a slot inside a rendered loop. `{% render_slot slots.col.0.content %}` names the body directly and emits the same markup; both are the parent's already-rendered output, so both are emitted live rather than escaped a second time. Any OTHER path — a plain context variable, or a `content` key on a dict that is not a slot entry — is escaped, because nothing has vouched for it.

### A function component with its own template

A component whose markup is a template names it with `template_name=` and returns the template's context (or `None` to render it with the assigns):

```python
from djust import Assign, component

@component(
    name="status_moves",
    assigns=[Assign("block", dict, required=True)],
    template_name="myapp/components/status_moves.html",
)
def status_moves(assigns):
    return {"block": assigns["block"]}
```

```django
{# myapp/components/status_moves.html #}
<section class="moves">
  {% for move in block.moves %}<button type="button" dj-click="move" dj-value-to="{{ move.key }}">{{ move.label }}</button>{% endfor %}
</section>
```

The template renders inside the page's `dj-root`, so its `dj-click` reaches the page's view. `manage.py check` knows it is a component template and does not report `djust.T012` for it. A function that returns a string is used as-is, as before.

The template is rendered with Django's `render_to_string(template_name, context)` and no request: autoescaping is on, context processors do not run (no `request`, `user` or `messages` unless you return them), and `{% csrf_token %}` renders nothing.

## Kanban board

`{% kanban_board columns=columns move_event="move_card" %}` draws a board whose cards drag between columns:

```python
columns = [
    {"id": "todo", "title": "To do", "color": "warning",
     "cards": [{"id": "c1", "title": "Write docs", "href": "/tasks/1/", "label": "docs"}]},
    {"id": "done", "title": "Done", "color": "success", "cards": []},
]
```

- `move_event` is sent when a card is dropped on another column, with `card_id`, `from_col` and `to_col`. The server decides whether the move is allowed.
- `add_card_event` (default `kanban_add_card`) is sent by each column's "+ Add card" button with the column id as `value`. `add_card_event=None` leaves the button out, for a board whose cards are created elsewhere.
- A card's `href` makes its title a link (`javascript:` and other unsafe schemes are refused).
- A card's `targets` lists the column ids it may move to, for a board whose cards follow a state machine: `{"id": "c1", "title": "A", "targets": ["doing", "done"]}`. While the card drags, only those columns take a drop and are marked `kanban-col-target`; elsewhere the browser shows no drop. Without `targets` every column is offered. `targets` (a list, any iterable of strings, or one string) is guidance for the reader, not authorization: your `move_event` handler must still check the move. Column ids may not contain whitespace (the list is space-separated; such an id logs a warning).
- A card moves by keyboard too: Tab to it, Space picks it up, the arrow keys choose a column (only the allowed ones), Enter or Space drops it there and sends the same `move_event`, and Escape (or moving focus away) cancels. Each step is announced to screen readers.
- A column's `color` is a theme name, `primary`, `success`, `warning`, `destructive`, `info` or `muted`, rendered as the class `kanban-col--<name>`. No `color` gives the stylesheet's default. Any other CSS colour (`"#6366F1"`) still works: an inline `style` by default; with `LIVEVIEW_CONFIG["csp_strict"]` a `data-dj-style-border-top-color` the client applies, so a strict CSP allows it too (it needs JavaScript; a theme name does not).
- `add_col_event` is deprecated (since 2.0, removed no earlier than 3.0.0): it has never drawn a control, and passing it warns once. Leave it out, and draw your own "Add column" control that sends your view's event.

The `KanbanBoard` class component draws a static board: its cards do not drag. It also takes `add_card_event=None` to leave the button out.

### Kanban board markup

The drag and drop is the client bundle's delegated behaviour, with no script of the board's own. It reads this markup, so a board you write by hand (to add per-card links, buttons, or your own layout) drags the same way:

```html
<div class="kanban" data-move-event="move_card">
  <div class="kanban-col" data-col-id="todo">
    <div class="kanban-card" draggable="true" data-card-id="c1" data-col-id="todo">...</div>
  </div>
  <div class="kanban-col" data-col-id="done">...</div>
</div>
```

| Element | Required | Read for |
|---|---|---|
| `.kanban[data-move-event]` | yes | the board; `data-move-event` names the event a drop sends |
| `.kanban-col[data-col-id]` | yes | a drop target; `data-col-id` is sent as `to_col` |
| `.kanban-card[draggable="true"][data-card-id][data-col-id]` | yes | a draggable card; `data-card-id` is sent as `card_id`, its `data-col-id` as `from_col` |
| `.kanban-card[data-targets]` | no | the column ids, space-separated, the card may move to; absent means any |
| `.kanban-card[tabindex="0"]` | for the keyboard | a card must take focus for the keyboard move |

The client adds `dragging` to the card while it is dragged (removed when the drag ends), `kanban-col-target` to each column it may drop on, and `kanban-col-over` to the column under it (removed when the pointer leaves it or the card drops). A keyboard move marks the card `kanban-card-grabbed` and the chosen column `kanban-col-over`. A drop on the card's own column sends nothing. Cards and columns may hold any other markup. Give each card and column a stable `dj-key` (the tag uses their ids) so a re-render after a move matches them by identity.

## Markdown editor

See the [Markdown Editor guide](markdown-editor.md) for optional Visual/Markdown editing,
native form integration, asset loading, table actions, the `bubble_menu` and `floating_menu`
options, theme variables and editing limitations.

## Voice input

`VoiceInput` uses the browser's speech recognition API. Include its script after
`djust/client.js`, alongside the component CSS:

```html
{% load static djust_components %}
<script src="{% static 'djust_components/voice-input.js' %}" defer></script>
{% voice_input event="transcribe" lang="en-US" continuous=True max_seconds=60 %}
```

The button starts recognition only after a user presses it. Each final
transcript sends `{text}` to the named event; interim text is displayed without
sending it. Recognition stops when focus leaves the component, the window loses
focus, the tab becomes hidden, navigation begins, the component is removed, or
the time limit expires. Pressing the microphone again stops recognition while
allowing the phrase in progress to finish. `max_seconds` defaults to 60 and is
bounded to 1–600. Without the API, the button is disabled and explains that voice
input is unsupported. Permission and recognition errors appear in the status
region. Existing application hooks named `VoiceInput` take precedence.

Speech recognition may send audio to a browser vendor's service; see
[Chrome's speech privacy documentation](https://www.google.com/chrome/privacy/whitepaper.html#speech)
and [Microsoft Edge's speech privacy documentation](https://learn.microsoft.com/en-us/legal/microsoft-edge/privacy#speech-recognition).
The component displays this disclosure beside the button. `disclosure` can
supply translated or application-specific text; a blank value restores the
default notice. The component itself does not record or store audio and sends
only final transcripts to djust. It does not require recognition to happen on
the device; the browser controls that choice. Your application controls how
transcripts are stored and used.

Treat transcripts as untrusted input. The client removes control characters,
bidirectional formatting characters and invalid Unicode surrogates, collapses
whitespace, and caps text at 2,000 Unicode characters. Validate again on the
server and render text with normal template escaping:

```python
from djust.components.components.voice_input import clean_transcript
from djust.decorators import event_handler

@event_handler()
def transcribe(self, text: str = ""):
    transcript = clean_transcript(text, max_length=500)
    if transcript:
        self.transcript = transcript
```

```html
<p>{{ transcript }}</p>
```

Cleaning a transcript does not authorize an action or make it safe HTML. Keep
ordinary application validation and authorization for any operation that uses
it. Browser regression tests simulate speech callbacks and verify real server
delivery; actual microphone permissions, recognition accuracy and vendor
service availability require testing on the browsers and devices you support.
