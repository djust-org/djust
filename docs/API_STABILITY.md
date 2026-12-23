# API Stability & Deprecation Policy

This document is the canonical, authoritative statement of djust's API-stability
commitment and its deprecation process. It defines exactly what the djust 1.0
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) promise covers, what
it explicitly does not cover, and how features are deprecated and removed.

Starting with djust **1.0.0**, djust adheres to Semantic Versioning. A 1.0
release is a deliberate stability commitment: application code written against
the public API of djust 1.0 will keep working across every 1.x release.

> For a lighter, user-facing walkthrough, see the
> [API Stability guide](website/guides/api-stability.md). This document is the
> full reference — the guide links back here for anything substantive.

## Table of Contents

1. [The SemVer Commitment](#the-semver-commitment)
2. [The Public API Surface](#the-public-api-surface)
3. [What Is NOT Covered](#what-is-not-covered)
4. [Deprecation Policy](#deprecation-policy)
5. [The Support Window](#the-support-window)
6. [Currently Deprecated Symbols](#currently-deprecated-symbols)
7. [Removed in 2.0.0](#removed-in-200)
8. [Template-Syntax Deprecations](#template-syntax-deprecations)
9. [Known Documented Items](#known-documented-items)

---

## The SemVer Commitment

Under Semantic Versioning, given a version `MAJOR.MINOR.PATCH`:

- **MAJOR** is incremented for incompatible (breaking) API changes.
- **MINOR** is incremented for backward-compatible feature additions.
- **PATCH** is incremented for backward-compatible bug fixes.

djust applies this strictly to its **public API surface** (defined below):

- A symbol in the public API surface is **never removed or changed
  incompatibly in a MINOR or PATCH release**. Removing or breaking a public
  symbol is a breaking change and may only happen in a MAJOR release.
- New public symbols may be **added** in any MINOR release (additive changes
  are backward-compatible).
- Bug fixes that correct behavior to match documented intent may ship in a
  PATCH release even if some code depended on the buggy behavior.

The 0.x series did **not** carry this guarantee — per SemVer, pre-1.0 versions
make no stability promise, and djust used that latitude. The commitment in this
document takes effect at **1.0.0**.

---

## The Public API Surface

The **public API** — the surface SemVer covers — is exactly the following:

1. **Top-level package exports.** Every name in `djust.__init__.py`'s `__all__`
   (59 symbols as of 2.0). `from djust import X` for any such `X` is a
   supported, stable import.

2. **The documented decorators.** Every name in `djust.decorators.__all__`
   (19 names as of 2.0). These include the core decorators (`event_handler`,
   `action`, `server_function`, `push_handler`, `permission_required`, `rate_limit`,
   `state`, `computed`, `debounce`, `throttle`, `cache`, `background`,
   `on_mount`) and the
   introspection predicates `is_event_handler`, `is_action`,
   `is_server_function` and `is_push_handler`. Two names are deliberately in
   `djust.decorators.__all__` only, not at the top level: `StateProperty` (the
   type `state()` returns) and `alters_data` (the Django-parity marker).

3. **Public `LiveView` / `LiveComponent` / `Component` methods.** The
   documented public methods and lifecycle hooks of these classes —
   `mount`, `get_context_data`, `render`, `handle_params`, `handle_info`,
   `start_async`, `as_view`, navigation/flash helpers, `get_state`,
   `get_object`, `has_object_permission`, `handle_tick`, and the
   `LiveComponent` lifecycle (`mount`, `set_parent`, `trigger_update`,
   `send_parent`, `unmount`, etc.). Subclassing `LiveView` /
   `LiveComponent` and overriding these hooks is the supported app-authoring
   pattern.

4. **Public mixins.** A mixin is part of the public API **if and only if it is
   re-exported from `djust.__init__.py`'s `__all__`** — for example
   `FormMixin`, `WizardMixin`, `DraftModeMixin`, `PresenceMixin`,
   `LiveCursorMixin`, `StreamingMixin`, `UploadMixin`, `FlashMixin`,
   `PageMetadataMixin`, `NotificationMixin`, `LiveTaskMixin`,
   `LoginRequiredMixin`, and `PermissionRequiredMixin`. These are the opt-in
   mixins applications add to their own `LiveView` subclasses.

5. **Registered template tags and filters.** The tags/filters registered by
   djust's template libraries — the Django `templatetags/` libraries
   (`djust_formsets`, `djust_flash`, `djust_pwa`, `djust_tutorials`,
   `live_tags`) and the Rust-bridge `template_tags/` (`url`, `static`,
   `live_render`, `dj_flash`, `djust_markdown`, `djust_client_config`,
   PWA-head tags, etc.).

6. **Documented configuration keys.** The documented `DJUST_CONFIG` /
   `DJUST_CONFIG` settings keys.

7. **The WebSocket wire protocol** — treated as a versioned contract. It is
   snapshot-pinned in `crates/djust_vdom/tests/wire_protocol_snapshot.rs` and
   `python/djust/tests/test_wire_protocol_snapshots.py`. Changes to the wire
   format are reviewed for client compatibility.

If a symbol is reachable through one of the routes above and carries no
`experimental` / `provisional` marker (see
[Known Documented Items](#known-documented-items)), it is stable under this
policy.

---

## What Is NOT Covered

The following are **internal** — they may change or be removed in any release,
including MINOR and PATCH, without notice:

- **Any underscore-prefixed name.** Modules (`djust._deprecation`, and any
  other `djust._*`), classes, functions, methods, and attributes whose name
  begins with `_` are framework-internal. They are not part of the public
  contract even when technically importable.

- **`djust.mixins.*` internal-composition mixins.** The mixins reachable only
  via `from djust.mixins import X` — for example `TemplateMixin`,
  `ContextMixin`, `RustBridgeMixin`, `HandlerMixin`, `RequestMixin`,
  `JITMixin`, `ComponentMixin`, `PostProcessingMixin`, `StreamsMixin`,
  `PushEventMixin`, `ModelBindingMixin`, `NavigationMixin`, and the
  `StickyChildRegistry` — are framework-internal building blocks composed
  **into** the `LiveView` base class. Application code subclasses `LiveView`,
  not these mixins directly. Only mixins re-exported from the top-level
  `djust` package (see point 4 above) are public. This is documented audit
  finding **F4** (see [Known Documented Items](#known-documented-items)).

- **Rust crate internals.** The internals of the `djust_core`,
  `djust_templates`, and `djust_vdom` crates and the `djust._rust` bindings
  beyond the snapshot-pinned wire protocol.

- **Anything reachable only by reaching *into* a submodule** that the
  top-level package does not re-export, and that this document does not list
  as public.

- **Debug-panel, dev-server, and hot-reload internals.** Developer tooling
  surfaces (debug panel, hot view replacement plumbing, error overlay
  internals) are not API-stable.

- **Anything documented as experimental or provisional.** As of 0.9.7 there
  are **zero** such symbols — the public surface is clean for the 1.0 freeze.

---

## Deprecation Policy

When a public symbol must be removed, it goes through a deprecation cycle
first. djust deprecations follow these hard rules:

### How a deprecation is announced

A feature deprecated in release *X.Y.0* is announced through **all** of:

1. **A runtime `DeprecationWarning`** emitted via the shared internal helper
   `djust._deprecation.warn_deprecated`. Routing every deprecation through one
   helper guarantees the message format, warning category, and `stacklevel`
   are consistent — the warning points at the *caller's* frame, not djust's
   internals.
2. **A `.. deprecated:: X.Y` docstring marker** on the deprecated symbol,
   naming the version it was deprecated in.
3. **A `### Deprecated` entry in `CHANGELOG.md`** for that release.
4. For **template-syntax** deprecations, a `djust_check` system-check warning
   (see [Template-Syntax Deprecations](#template-syntax-deprecations)).

djust uses plain **`DeprecationWarning`** — visible by default under `-W` and
surfaced by pytest — paired with a concrete removal version.
**`PendingDeprecationWarning` is not used by djust**: rather than emit a
"pending" warning, djust deprecates only once it can commit to a concrete
removal floor.

### The migration-path rule

**Every deprecation must ship with a concrete migration path.** The warning
message and the CHANGELOG `### Deprecated` entry must both name the
replacement ("use X instead"). There is no deprecation without a documented
way forward. The `warn_deprecated` helper takes an `instead=` argument
precisely to make this the easy default.

---

## The Support Window

This is the core stability promise:

- **A symbol deprecated during the `1.x` series is removed no earlier than the
  next MAJOR release.** Concretely: **deprecated-in-`1.Y` → removed no earlier
  than `2.0.0`.** A deprecated public symbol is never removed in a MINOR or
  PATCH release.

  This is the strict SemVer reading — removing a public symbol is a breaking
  change, and breaking changes are MAJOR-only. It is the strongest stability
  promise djust can make, and it is the appropriate one for a framework making
  a deliberate 1.0 commitment. A deprecated symbol may linger for the rest of a
  major series; that is the deliberate cost of the guarantee.

- **0.x carve-out.** Three symbols were deprecated during the `0.x` series
  (`@event`, `LiveViewForm`, and the `_legacy` theming module — see below).
  SemVer permitted removing them in any `0.x` release. Rather than yank them at
  `1.0.0`, the policy gives 1.0 adopters one full minor cycle of overlap:
  **these three symbols were scheduled for removal no earlier than `1.1.0`**,
  and djust `2.0.0` removed them (see [Removed in 2.0.0](#removed-in-200)).

### The 1.4 bridge and 2.x (direction, 2026-10-19)

The project owner settled this direction for the 1.4 → 2.0 transition. The
SemVer rules above are unchanged by it.

> **Amended 2026-11-11.** There will be no 1.4 release: the bridge described
> below shipped in 1.3.x (every 2.0 removal warns "since 1.3"), `main` is the 2.0
> line, and the 1.3 line takes security and serious fixes only. The rules in this
> section still hold for 1.3.x: it keeps every import, default and `__all__`
> name. The migration guide and checker are 2.0 work (#4022, #4023).

- **1.4 keeps compatibility.** It keeps every existing import, every default,
  and the current `djust.__all__` and `djust.decorators.__all__`, so the
  star-import surface (`from djust import *`) is the same as 1.3's. 1.4 adds
  warnings that name each 2.0 removal and its concrete replacement, a
  migration guide and checker, and an opt-in for the strict contracts. Every
  new warning names the release it was deprecated in, its replacement and its
  removal floor, as [the migration-path rule](#the-migration-path-rule)
  requires.
- **Removing a name from `__all__` is a removal.** It changes what
  `from djust import *` binds, so it counts as removing a public symbol and
  may only happen in a MAJOR release. Moving a name out of `__all__` in 1.4
  is not allowed, even if the name stays importable.
- **2.x has no broad compatibility mode.** 2.0 removes the announced legacy
  surfaces. It does not ship a `djust.compat` module or setting that keeps
  the legacy runtime available through 2.x. A narrow, non-behavioural alias
  needs its own review and must not keep a legacy code path reachable.

---

## Currently Deprecated Symbols

The one access pattern deprecated during the `1.x` series (dict-style
`block.super` reads in a bridged tag) was removed in `2.0.0`; see below. One
tag argument is deprecated on the 2.0 line (`exposure_policy = "legacy"`,
deprecated earlier on the 2.0 line, was removed in `2.0.0`; see below):

### `{% kanban_board add_col_event=... %}` → nothing (it did nothing)

`add_col_event` has never drawn a control: the board accepted it and ignored
it. It is deprecated since 2.0 and removed no earlier than `3.0.0`. Passing it
raises one `DeprecationWarning` through `warn_deprecated` per process; the board
renders exactly as before. Leave it out, and draw your own "Add column" control
that sends your view's event (#4134).


### Component argument aliases → their current names (#4207)

Each still works, is deprecated since 2.0 and removed no earlier than `3.0.0`.
Using one raises one `DeprecationWarning` per process through `warn_deprecated`:

- `{% slider %}` and `{% currency_input %}`: `min` / `max` → `min_val` / `max_val`
- `{% date_picker range=... %}` → `is_range`
- `{% split_button open=... %}` → `is_open`
- `{% dj_button variant="danger" %}` → `variant="destructive"`
- `Dropdown(items=[{...}])` → `DropdownItem` objects; `Tabs(tabs=[{...}])` → `TabItem` objects

---

## Removed in 2.0.0

The three symbols that carried the 0.x carve-out floor were removed in
djust `2.0.0`. Importing them now raises `ImportError` (or `AttributeError` for
`djust.event` / `djust.LiveViewForm`). The dict-style `block.super` reads,
deprecated in 1.3, were removed too, as were the eight component mixins and the
`social_auth_providers` context processor, which had also warned since 1.3.
The inert `@optimistic` and `@client_state` decorators were removed without a
1.3 warning; see their section.

<!-- BEGIN GENERATED removed-sections:2.0: do not edit by hand; edit docs/removed/2.0/stability/ and run make generated-docs -->

### `@event` → `@event_handler`

`@event` was a deprecated alias for `@event_handler`, with identical behavior.
Migration is a mechanical rename:

```python
# Before
from djust.decorators import event

@event
def increment(self):
    self.count += 1

# After
from djust.decorators import event_handler

@event_handler
def increment(self):
    self.count += 1
```

### `LiveViewForm` → `django.forms.Form`

djust's form reactivity comes from `FormMixin` on the `LiveView`, not from a
special form base class; `LiveViewForm` only added two helpers to Django's
`forms.Form`. Migrate by subclassing `django.forms.Form` directly. If you called
`form.get_field_errors_json()`, use `json.dumps(form.errors)`; for
`form.get_field_value(name)`, read `form.cleaned_data` (or `form.data` before
validation):

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImportError)
from djust.forms import LiveViewForm

class ContactForm(LiveViewForm):
    name = forms.CharField()
```

```python
# After
from django import forms

class ContactForm(forms.Form):
    name = forms.CharField()
```

### The `_legacy` theming module

The `djust.theming.themes._legacy` module — its `THEMES` dict and the
`get_theme()` / `list_themes()` functions, and the `Theme`, `Typography`,
`Spacing`, `BorderRadius`, `Shadows`, `Animations` and `ComponentStyles` classes
that `djust.theming.themes` re-exported from it — is gone. Migrate to the
design-system API:

```python
# Before
from djust.theming.themes._legacy import get_theme

theme = get_theme("dark")

# After
from djust.theming.theme_packs import get_design_system

theme = get_design_system("dark")
```

### JSX-style `<Rust…/>` template tags → `djust.components.components`

A template tag such as `<RustButton id="save" label="Save" />` renders through a
Rust component path that djust 2.0.0 removes. Each render of one emits a
`DeprecationWarning` (deprecated since 1.3, removed no earlier than 2.0.0). In
2.0 the tag is a template error. Render the matching
`djust.components.components` component instead:

```python
# Before (template)
# <RustButton id="save" label="Save" variant="primary" />

# After (view)
from djust.components.components import Button

save_button = Button("Save", variant="primary")  # template: {{ save_button }}
```

### Dict-style `block.super` reads in a bridged tag → `block.super()`

Before `{{ block.super }}` became lazy, a Python-bridged tag received `block` as a
`dict` (`{"super": "<rendered parent>"}`). It now receives a lazy object with Django's
own `BlockNode` shape, whose `super()` method renders the parent when it is read.
The dict-style reads were deprecated in 1.3 and removed in 2.0.0:

- `block["super"]` raises `TypeError` (not subscriptable), with a message naming
  `block.super()`, and `dict(block)` raises the same error;
- `block.get("super")`, `block.values()` and `block.items()` raise `AttributeError`.

None of them renders the parent. Django's own resolution (`Variable("block.super")`,
`{% blocktranslate with s=block.super %}`) is unaffected: it falls through the
`TypeError` to `super()` exactly as it does for a `BlockNode`.

```python
# Before
parent_html = context["block"]["super"]

# After
parent_html = context["block"].super()
```

### The eight component mixins → `djust.components.descriptors`

`AccordionMixin`, `TabsMixin`, `ModalMixin`, `CollapsibleMixin`, `SheetMixin`,
`DropdownMixin`, `TooltipMixin` and `CarouselMixin`, with their `*State`
classes, are gone from `djust.components` and `djust.components.mixins`
(deprecated since 1.3). Importing one raises `ImportError`. `ComponentMixin`,
`TypedState` and `DataTableMixin` stay.

Declare the matching descriptor on the view instead. It holds the state and
registers its event handler; the template reads the state off the attribute.

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImportError)
from djust.components.mixins import TabsMixin

class SettingsView(TabsMixin, LiveView):
    def mount(self, request, **kwargs):
        self.init_tabs("nav", active="general")
```

```python
# After
from djust import LiveView
from djust.components.descriptors import Tabs

class SettingsView(LiveView):
    nav = Tabs(active="general")  # template: {{ nav.active }}
```

Each descriptor answers the events its mixin handled, including the defaults
its tag emits (#4037): one through `Meta.event`, the rest as `@event_handler`
methods named in `Meta.events`. Each event is registered on the view as well,
so a tag's event reaches the single instance of its component without
`component_id`; with two instances of one type, the tag's `component_id=`
names the target.

| Mixin handlers | Descriptor `Meta.event` | Descriptor `Meta.events` |
| --- | --- | --- |
| `accordion_toggle` | `accordion_toggle` | none |
| `set_tab` | `set_tab` | none |
| `toggle_collapsible` | `toggle_collapsible` | none |
| `open_modal`, `close_modal`, `toggle_modal` | `toggle_modal` | `open_modal`, `close_modal` (the `{% modal %}` default `close_event`) |
| `open_sheet`, `close_sheet` | `toggle_sheet` | `open_sheet`, `close_sheet` (the `{% sheet %}` default `close_event`) |
| `toggle_dropdown`, `close_dropdown` | `toggle_dropdown` | `close_dropdown` |
| `show_tooltip`, `hide_tooltip` | `toggle_tooltip` | `show_tooltip`, `hide_tooltip` |
| `carousel_prev`, `carousel_next`, `carousel_go` | `carousel_go` | `carousel_prev`, `carousel_next` (the `{% carousel %}` default `prev_event` / `next_event`) |

The `init_*()` and `get_*_ctx()` helpers have no equivalent: the descriptor's
constructor arguments and attribute replace them.

### `djust.auth.social.social_auth_providers` → `{% auth_providers auth %}`

The context processor and the `djust.auth.social` module are gone (deprecated
since 1.3). A `TEMPLATES` entry that still lists the processor fails startup
with `ImproperlyConfigured` naming the replacement. Delete the entry and render
the buttons with the account kit's tag:

```html
<!-- Before: settings listed "djust.auth.social.social_auth_providers" -->
{% for provider in oauth_providers %}
  <a href="{{ provider.login_url }}">{{ provider.icon }} {{ provider.label }}</a>
{% endfor %}

<!-- After -->
{% load djust_auth %}
{% auth_context as auth %}
{% auth_providers auth %}
```

`auth.providers` is the same list for a template that renders its own buttons.
Each item has `id` (was `name`), `label` and `login_url`. The built-in backends
leave its `icon` empty, so take the icon from the `auth_provider_icon` filter
(`{{ provider.id|auth_provider_icon }}`).
Python code that called the function can read
`get_account_backend().providers(request)` from `djust.auth.accounts.registry`.

### `_drain_announcements` / `_drain_focus` → a live region and `JS.focus()`

The WebSocket consumer and the SSE runtime drain two duck-typed methods on the
view behind `hasattr`: `_drain_announcements()` (sends an `accessibility` frame)
and `_drain_focus()` (sends a `focus` frame). No 1.x release has ever defined
either: `mixins/accessibility.py` (with `announce()` / `focus()`) shipped only in
the 0.6.0 and 0.7.0 tags, which are not ancestors of `main`, and no tag from 0.9.0
on has it. The shipped client assigns no `window.djust.accessibility`, so the
frames reach only an object the application's own script defines, and the HTTP
fallback never drained them.

The names are underscore-prefixed, which this policy treats as internal. They are
deprecated rather than deleted because the `accessibility` and `focus` frames are
part of the wire protocol (point 7 above) and `djust.d.ts` types
`window.djust.accessibility`, so an application can have supplied both halves.

Defining either method on a `LiveView` subclass (in its body or through a mixin)
emits one `DeprecationWarning` per hook at the `class` statement. A hook added
after the class exists (`setattr`, a decorator, an instance attribute) is not
detected and does not warn. Behaviour is unchanged until 2.0.0, where the flush is
removed. Migrate to a live region the view renders and `JS.focus()` through
`push_commands()` (see the [accessibility guide](website/guides/accessibility.md#announcing-a-change-and-moving-focus-from-the-server)).
The replacement is not identical: a live region announces only when its text
changes, so the same message sent in two turns in a row announces once, and
several messages in one turn must be rendered together. The guide shows the
workaround (alternate a no-break-space suffix).

```python
# Before
class OrderView(LiveView):
    def _drain_announcements(self):
        out, self._said = self._said, []
        return out

# After: render the message into <p role="status" aria-live="polite">{{ status }}</p>
class OrderView(LiveView):
    @event_handler()
    def save(self):
        self.status = "Order saved"
        self.push_commands(JS.focus("#order-summary"))
```

---

### `use_actors` and the actor system → the standard runtime

`use_actors = True` moved a view's state and rendering into a per-session Tokio
actor in the Rust extension. It was experimental, WebSocket-only, and could not
run under explicit exposure. djust `2.0.0` removed it, together with
`djust._rust.create_session_actor`, `get_actor_stats`, `SessionActorHandle` and
`SupervisorStatsPy`. The system checks `djust.V017` and `djust.V020`, which
only reported on actor views, are retired; their IDs are not reused.

A `LiveView` subclass that sets a truthy `use_actors` raises
`ImproperlyConfigured` when the class is created, naming the class. A value the
class-creation check cannot see (set on the instance, or assigned to the class
later) raises the same error right after `mount()`, on every transport. Delete
the attribute:

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImproperlyConfigured)
class Dashboard(LiveView):
    use_actors = True
```

```python
# After
class Dashboard(LiveView):
    ...
```

The view then runs on the standard runtime, which already runs one turn at a
time per connection. For work that should not block a turn, use
`start_async()` or `@background`. `use_actors = False` is accepted and has no
effect; delete it too. Importing one of the removed `djust._rust` names raises
`ImportError`.

### `@optimistic` and `@client_state` → nothing (they did nothing)

Both decorators only recorded metadata that nothing read: no client code
applied an optimistic update for `@optimistic`, and the client bus that was
to consume `@client_state` was deleted as dead code in #2680. A decorated
handler behaved exactly like an undecorated one. djust `2.0.0` removed both
(#4006). `from djust import optimistic`, `from djust.decorators import
client_state` and the attribute reads raise `ImportError` with a message that
names the replacement and this guide (so `hasattr()` raises rather than
returning `False`, as for the signed snapshot below). Delete the decorator; the
handler keeps working as before:

```python
# Before (removed in 2.0, #4006)
from djust.decorators import client_state, event_handler, optimistic

@optimistic
@event_handler
def increment(self):
    self.count += 1

@client_state(keys=["filter"])  # removed in 2.0, #4006
@event_handler
def update_filter(self, filter: str = ""):
    self.filter = filter

# After
from djust.decorators import event_handler

@event_handler
def increment(self):
    self.count += 1

@event_handler
def update_filter(self, filter: str = ""):
    self.filter = filter
```

For an update that shows in the browser before the server answers, use the
client-side `JS` commands (`dj-click` with a `JS` chain, or `optimistic_rules`
on a descriptor component). To keep two values in step, update both in one
handler; the one render sends both.

These were not deprecated in 1.3.x: no warning preceded the removal, because
the decorators had no behaviour a project could depend on.

### The legacy signed snapshot → `state(..., persist="client", client=True)`

A view that set `enable_state_snapshot = True` had every public attribute
signed (`djust.security.sign_snapshot`) and sent to the browser on the mount
frame and after each event. On back-navigation the browser echoed the token,
and `LiveView._restore_snapshot()` applied it in place of `mount()`. djust
`2.0.0` removed that snapshot: `djust.security.state_snapshot`
(`sign_snapshot`, `unsign_snapshot`, `SNAPSHOT_SALT`),
`LiveView._restore_snapshot()`, `NonPersistableStateError` and the `strict=`
argument of `LiveView._capture_snapshot_state()`.

Importing `sign_snapshot`, `unsign_snapshot` or `SNAPSHOT_SALT` from
`djust.security` raises `ImportError` naming the replacement; so does reading
one as an attribute, so `hasattr()` raises rather than returning `False` (an
`AttributeError` from a module `__getattr__` would lose the message on
`from ... import`). A view class that defines `_restore_snapshot()` is refused
with `ImproperlyConfigured`, when the class is created and on the mount path. A legacy view no
longer sends a token, and a token a 1.x server signed is refused.
The session copy `enable_state_snapshot` also restored from is removed with
the attribute (next section), so a legacy view mounts fresh on Back.
Declare what the browser may hold:

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (1.3): refused in 2.0
class WizardView(LiveView):
    enable_state_snapshot = True

    def mount(self, request, **kwargs):
        self.step = 1
```

```python
# After
class WizardView(LiveView):
    step = state(1, persist="client", client=True)

    def get_context_data(self, **kwargs):
        return {"step": self.step}
```

The token is still signed, bound and aged by the server; only its contents
changed. `get_max_age` and `DEFAULT_MAX_AGE` stay importable from
`djust.security`. `DJUST_STATE_SNAPSHOT_MAX_AGE` is now read in one place: a
whole number of seconds from 1 to 86400 is used as given, a larger value is
capped at 86400, and anything else falls back to 3600 with a warning.
`LiveView._should_restore_snapshot()` remains the hook that can refuse a
token.

### `enable_state_snapshot` and `PersistentLiveView` → `state(..., persist="server")`

A legacy view that set `enable_state_snapshot = True` (or subclassed
`PersistentLiveView`, which set it) had its whole public and private state
saved to the session after every WebSocket or SSE event, and restored in place
of `mount()` when the socket reconnected; a sticky child that also opted in
was saved under its sticky key. djust `2.0.0` removed the attribute, the class,
that save and restore, and system check `djust.V011`.

A view that still sets `enable_state_snapshot` to a true value is refused with
`ImproperlyConfigured`, when the class is created and again on the mount path
(an instance attribute, a class attribute assigned later, or a mixin whose
`__init_subclass__` skips `super()`). `False` is accepted. Importing
`PersistentLiveView` from `djust` or `djust.live_view` raises `ImportError`
naming the replacement. Declare the fields that must survive a reconnect:

```python
# Before (1.3)
class CartView(PersistentLiveView):
    def mount(self, request, **kwargs):
        self.items = []

# After
class CartView(LiveView):
    items = state([], persist="server")

    def get_context_data(self, **kwargs):
        return {"items": self.items}
```

`mount()` runs on every reconnect, then the declared fields come back and
`handle_restore()` runs. The page-POST fallback's session copy went too (next
section). `djust.C304` now warns about a `client=True` field with a
credential-like name.

### `event_security` `"open"` and `"warn"` → `@event_handler` on every handler

`"open"` let a client event call any public method of a view; `"warn"` let it
and logged a deprecation warning. Neither applied to the page-POST fallback,
which always refused an undecorated method, so the same event behaved
differently by transport. djust `2.0.0` removed both modes (#4101): every
transport runs one check (`websocket_utils._check_event_security`) and refuses
a method without `@event_handler`, naming the method and the decorator in the
`DEBUG` error. Outside `DEBUG` every transport answers `"Event rejected"` both
for a refused method and for a name that does not exist (the page POST used to
answer `"Event handler not found"`), so the answer does not reveal which
methods a view has. `LiveComponentTestClient.send_event` refuses the same
methods, raising `EventRejectedError`. A project that still sets
`LIVEVIEW_CONFIG['event_security']` (or `DJUST_CONFIG['event_security']`) to
`"open"` or `"warn"`, in any case, fails startup with `ImproperlyConfigured`
and the replacement; any other value except `"strict"` fails startup as an
unknown value. `"strict"` (any case) is accepted and does nothing; delete it
when convenient.

```python
# Before (removed in 2.0, #4101)
LIVEVIEW_CONFIG = {"event_security": "warn"}

class Counter(LiveView):
    def mount(self, request, **kwargs):
        self.count = 0

    def increment(self, **kwargs):  # ran under "open" / "warn"
        self.count += 1

# After
from djust.decorators import event_handler

class Counter(LiveView):
    def mount(self, request, **kwargs):
        self.count = 0

    @event_handler
    def increment(self):
        self.count += 1
```

`strict` has been the default since 0.2.1, so a project that never set the
key is unaffected. System check `djust.T019` now reports every template
binding to an undecorated method, which it used to skip under the two modes.

### Legacy view state between requests → `state(..., persist="server")`

Until 2.0 a legacy-exposure view kept three things between requests that it no
longer keeps:

- its `_private` attributes, saved in the session (`liveview_<path>__private`)
  by the page GET and each page-POST fallback request and put back on the next
  one;
- its public context and its components' state (`liveview_<path>`,
  `liveview_<path>_components`, and a `__mount_work` loading marker), which
  the next page-POST fallback request restored instead of running `mount()`;
- its compiled renderer and diff baseline, stored in the state backend under
  the session and page and reused by the next request or reconnect.

djust `2.0.0` removed all three, `LIVEVIEW_CONFIG['view_state_in_session']`
(refused with `ImproperlyConfigured` at startup, in `LIVEVIEW_CONFIG` or
`DJUST_CONFIG`) and system check `djust.C027`. A legacy view still mounts,
renders and handles events within one connection; each page-POST fallback
request mounts it again, and `handle_restore()` is not called for it. An event
for an interactive component the previous answer rendered is refused with 400,
as on an explicit view. Declare what must survive on an explicit view:

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (1.3): the fallback kept self.offset in the session
class FeedView(LiveView):
    exposure_policy = "legacy"

    def mount(self, request, **kwargs):
        self.offset = 0
```

```python
# After
class FeedView(LiveView):
    offset = state(0, persist="server")

    def get_context_data(self, **kwargs):
        return {"offset": self.offset}
```

### Time-travel debugging → the debug panel's State tab

Time-travel debugging recorded a view's state before and after every event
(`time_travel_enabled = True`). Recording and the bug-capture Share button
worked on explicit views too, as a redacted read-only history; jumping the
view back to a recorded state, restoring one component, and replaying an event
from a past state (with edited parameters, on a new branch) worked only on
legacy views. djust `2.0.0` removed it (#4184): the `djust.time_travel` module
(`TimeTravelBuffer`, `EventSnapshot`), the per-view buffer, the
`time_travel_jump`, `time_travel_component_jump`, `forward_replay` and
`bug_capture_share` WebSocket frames, the client events
`djust:time-travel-state`, `djust:time-travel-event` and
`djust:bug-capture-share-result`, the debug panel's Time Travel tab,
`djust.bug_capture.encode_view_state()` (which read the buffer), the
`LIVEVIEW_CONFIG` keys `time_travel_enabled` and `time_travel_max_events`, and
system checks `djust.C501`, `djust.C502` and `djust.V014`.

**Lost:** stepping the view back to an earlier state, restoring one component,
and replaying an event forward with edited parameters. **Kept:** the per-event
history (the debug panel's **State** tab lists each event with the state after
it and what changed), the Events tab's "Replay this event" button, and Share,
which moved to the State tab and now builds the capture in the browser with
the event's real patches, leaving out the names in
`DJUST_CONFIG['bug_capture_default_scrub']`.

A view that sets `time_travel_enabled` or `time_travel_excluded_fields` to a
true value is refused with `ImproperlyConfigured` when the class is created,
and again on the mount path. The removed config keys are refused at startup.
`from djust import time_travel` and
`from djust.bug_capture import encode_view_state` raise `ImportError` naming
the replacement. An older client that still sends one of the removed frames
gets the standard `Unknown message type` error; the connection keeps working.

A capture can still be built in code from the states you choose:

```python
from djust.bug_capture import BugCapture, scrub_fields

blob = BugCapture(
    state_before={"step": "claimant"},
    state_after={"step": "vehicle"},
    vdom_patches=[],
    event_name="next_step",
).encode(scrub=scrub_fields("password"))
```

### `reset_view_state` and `eval_handler` → nothing

The observability endpoints `reset_view_state/` and `eval_handler/`, their
dry-run helper `djust.observability.dry_run` (`DryRunContext`,
`DryRunViolation`) and the MCP tools `eval_handler` and `reset_view_state`
were removed in djust `2.0.0`. They worked only on views that state
`exposure_policy = "legacy"`; every other view got `409`, so they leave with
the legacy policy. The read-only endpoints and their MCP tools stay.

### `djust_components/table.html` and the `table_*` filters → the native `{% data_table %}`

Under Django's template engine `{% data_table %}` was an inclusion tag over
`djust_components/table.html`, a second implementation of the table that drew
none of the native-only features (`expandable`, `editable_columns`,
`exportable` ...) and differed from the Rust engine's table in markup. djust
`2.0.0` removed it (#3869): the tag is now a simple tag that hands the native
`DataTableHandler` the same operands the Rust engine does, so both engines draw
the same bytes. Removed with the template: the filters `table_cell`,
`table_href`, `table_has_href`, `table_width` and `table_width_attrs` of
`djust_components_tags`.

**Lost:** a project override of `djust_components/table.html` (the documented
way to change the row-click script's `/static/` prefix) has no effect, and a
template that used the filters outside `table.html` must read the row itself
(`{{ row.name }}` in a loop over your own rows). **Kept:** every argument of
`{% data_table %}`, and every feature the tag documented, which now works under
Django's engine too.

The markup is the native table's (no whitespace between elements, `data-row-key`
on rows, the handler's classes and wrappers), so CSS or tests written against the
old `table.html` markup may need new selectors. The row-click script is
`/static/djust_components/data-table-row-click.js` with a fixed `/static/` prefix;
serve it from there or load it yourself.

### `djust.react` / `ReactMixin` → JavaScript hooks

`djust.react` (`ReactMixin`, `react_components`, `register_react_component`)
turned a capitalized tag such as `<Counter initialCount="0" />` into a
placeholder `<div data-react-component="Counter">` that the server post-processed
and that only a demo Counter ever hydrated on the client. djust `2.0.0` removed
it (#4006), together with the client's `initReactCounters`. `from djust import
ReactMixin` (and the other two names) raises `ImportError` naming the
replacement and the migration guide, and a capitalized tag in a template is a
template error that names the same replacement. HTML reads element
names in any case, so an ordinary HTML or SVG element spelled in capitals or mixed
case (`<DIV>`, `<BR>`, `<TextArea>`) is still HTML; the component shape, a
self-closing non-void element such as `<Button label="x" />`, and a name HTML
does not have, such as `<Widget>`, are refused. Mount a
client-side widget with a hook:

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed in 2.0, #4006)
from djust import LiveView, ReactMixin

class Page(ReactMixin, LiveView):
    template = '<div dj-root><Counter initialCount="0" /></div>'
```

```python
# After
from djust import LiveView

class Page(LiveView):
    exposure_policy = "explicit"
    template = '<div dj-root><div dj-hook="Counter" dj-hook-value-initial="0"></div></div>'
```

```javascript
window.djust.hooks.Counter = {
  mounted() { this.el.textContent = this.el.dataset.initial || "0"; },
};
```

### The legacy exposure and parameter policies → explicit exposure and strict parameters

djust `2.0.0` keeps one exposure policy and one parameter policy (#4199).
`exposure_policy = "legacy"` (the 1.x attribute walk) raises
`ImproperlyConfigured` when the class is created, and again on construction for
a value the class statement did not show.
`@event_handler(parameter_policy="legacy")` and
`@server_function(parameter_policy="legacy")` raise when the decorator applies.
`cancel_async_on_disconnect = True` raises when the class is created, and the
`LIVEVIEW_CONFIG` / `DJUST_CONFIG` keys `event_parameter_policy`,
`reauth_on_event` and `reauth_server_turn_interval` raise at startup. Each
error names the replacement. The system checks `djust.V028`, `djust.V032`,
`djust.C045` and `djust.V036`, which reported those spellings, are retired;
their IDs are not reused.

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImproperlyConfigured)
class Cart(LiveView):
    exposure_policy = "legacy"

    def mount(self, request, **kwargs):
        self.count = 0

    @event_handler(parameter_policy="legacy")
    def add(self, item_id):
        self.count += 1
```

```python
# After
class Cart(LiveView):
    count = state(0, persist="server")

    @event_handler
    def add(self, item_id: int):
        self.count += 1
```

The template sends `dj-value-item-id` instead of `data-item-id`.
`exposure_policy = "explicit"` and `parameter_policy="strict"` are accepted and
do nothing. `python manage.py djust_exposure_inventory --fix` reads 1.3 code
and makes the mechanical part of the change; it is the only code that may
import a module stating the removed spellings. A module imported while Django
starts (a URLconf, an `AppConfig.ready()`) is refused before the command runs,
so delete its line by hand.

### `LIVEVIEW_CONFIG`, `DJUST_TENANTS` and `DJUST_PWA_*` → `DJUST_CONFIG`

djust `2.0.0` reads one settings dictionary. Startup raises
`ImproperlyConfigured` while an old name is set, and for any key of
`DJUST_CONFIG` that djust does not read. The keys nothing read
(`websocket_compression`, `loading_grouping_classes`, `service_worker`) and the
second name `csp_strict_styles` are refused too. The system checks
`djust.C301`, `djust.C302`, `djust.C303` and `djust.C039`, which looked at those
keys, are retired; their IDs are not reused.

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImproperlyConfigured)
LIVEVIEW_CONFIG = {"worker_threads": True}
DJUST_TENANTS = {"REQUIRED": True}
DJUST_PWA_NAME = "Orders"
```

```python
# After
DJUST_CONFIG = {"worker_threads": True, "TENANT_REQUIRED": True, "PWA_NAME": "Orders"}
```

<!-- END GENERATED removed-sections:2.0 -->

## Template-Syntax Deprecations

djust has a **second** deprecation track, separate from Python
`DeprecationWarning`s: deprecations of **template syntax**. These cannot be
announced via a Python warning (templates are not Python), so they are surfaced
through djust's system-check framework and reported by
`manage.py djust_check`.

Two such template-syntax deprecations exist today:

- **T001** — the `@click` / `@input` event-attribute shorthand. Migrate to the
  `dj-click` / `dj-input` directive form.
- **T014** — the `data-dj-id` attribute form. Migrate to `dj-id`.

All are reported as system-check warnings with a `fix_hint` naming the
replacement syntax, mirroring the migration-path rule above. This is documented
audit finding **F6**.

---

## Known Documented Items

Items surfaced by the 1.0 public-API audit are recorded here. F4 is a known,
deliberate fact about the API surface; F3 was a deferred additive change that
has since shipped (see below).

### F3 — four decorators re-exported from the top-level `djust` package ✅ resolved

The decorators `cache` and `background` are **stable** and part of the public
API. (`optimistic` and `client_state` were in this group until djust 2.0
removed them; see [Removed in 2.0.0](#removed-in-200).) They were originally reachable only via
`from djust.decorators import ...`; as of
[#1489](https://github.com/djust-org/djust/issues/1489) they are also
re-exported from the top-level `djust` package's `__all__`, so the canonical,
supported import path is now simply:

```python
from djust import cache, background
```

The `from djust.decorators import ...` path continues to work unchanged. The
1.0 public-API audit originally recorded F3 as a deliberate 1.0-freeze
deferral; the re-export is a purely additive, SemVer-safe change and was
implemented in the v1.0.0rc4 cycle.

### F4 — `djust.mixins.*` internal-composition mixins are not public

As stated in [What Is NOT Covered](#what-is-not-covered), the mixins reachable
only via `from djust.mixins import X` are framework-internal composition
building blocks. They are exported from `djust.mixins.__all__` for the
framework's own internal use, but they are **not** part of the stable public
API. Application code subclasses `LiveView` (which composes these mixins
internally) and uses only the public mixins re-exported from the top-level
`djust` package.

---

## See Also

- [API Stability guide](website/guides/api-stability.md) — the user-facing
  walkthrough of this policy.
- [`CHANGELOG.md`](../CHANGELOG.md) — `### Deprecated` entries record every
  deprecation.
- [Security Guidelines](SECURITY_GUIDELINES.md) — the sibling contributor
  policy document.
- [System Checks Reference](system-checks.md) — all `djust_check` check IDs,
  including the template-syntax deprecation checks T001 and T014.

## Experimental shared clocks (1.3.x)

`djust.clocks` (`RoomClock`, `ClockTick`, `Publish`, `Stop`, `SharedPoll`),
`PresenceMixin.room_clock`, the `clock_workers` pool setting, and the clock
helpers in `djust.testing` are opt-in and **experimental for at least one minor
release**. They are an explicit exception to the stable 1.x surface while the
API is evaluated. Existing per-session ticks and push/presence behavior retain
their stability commitments. Phases 1–3 are process-local; distributed ownership
is deferred.

<!-- generated-doc prose-sha256: c347aae70cd2 -->
