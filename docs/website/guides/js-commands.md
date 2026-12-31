# JS Commands

JS Commands are the djust equivalent of Phoenix LiveView 1.0's `Phoenix.LiveView.JS` module. They let you bind a chain of DOM operations to an event attribute and run them **client-side, without a server round-trip** — but still have the option to mix in a server `push` when you need one.

They're the fastest path to closing the DX gap with Phoenix on animation, optimistic UI, and component-scoped interactions.

Eleven commands are supported:

| Command | What it does |
|---------|--------------|
| `show` | Unhide an element (set `display`, remove `hidden`) |
| `hide` | Set an element's `display` to `none` |
| `toggle` | Flip between shown and hidden |
| `add_class` | Add one or more CSS classes |
| `remove_class` | Remove one or more CSS classes |
| `transition` | Add classes, wait *N* ms, then remove them (for CSS animations) |
| `set_attr` | Set an HTML attribute |
| `remove_attr` | Remove an HTML attribute |
| `focus` | Move keyboard focus |
| `dispatch` | Fire a `CustomEvent` on the target |
| `push` | Send a server event (the escape hatch for server round-trips) |
| `set_local` / `toggle_local` | Update browser-local state (`data-dj-local`), optionally optimistically |
| `optimistic_append` | Append a pending item to a list container until the paired `push` confirms or rolls back |
| `optimistic_prepend` | Prepend a pending item to a list container until the paired `push` confirms or rolls back |
| `optimistic_remove` | Hide a list item optimistically in place until the paired `push` confirms or rolls back |

---

## Quick start

### From a Python view

```python
from djust import LiveView
from djust.js import JS

class ModalView(LiveView):
    template_name = "modal.html"

    def mount(self, request, **kwargs):
        self.open_modal = JS.show("#modal").add_class("open", to="#overlay").focus("#modal-title")
        self.close_modal = JS.hide("#modal").remove_class("open", to="#overlay")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(open_modal=self.open_modal, close_modal=self.close_modal)
        return context
```

```html
<!-- modal.html -->
<button dj-click="{{ open_modal }}">Open modal</button>

<div id="overlay" class="fixed inset-0 bg-black/50"></div>
<div id="modal" style="display: none;">
    <h2 id="modal-title">Edit profile</h2>
    <button dj-click="{{ close_modal }}">Close</button>
</div>
```

Clicking "Open modal" runs three ops locally with zero latency:
1. `show` on `#modal`
2. `add_class("open")` on `#overlay`
3. `focus` on `#modal-title`

The server never hears about it.

### From a `dj-hook`

```javascript
window.djust.hooks = {
    FlashMessage: {
        mounted() {
            // Programmatic chain from a hook — Phoenix 1.0 parity.
            this.js()
                .transition("flash-in", { time: 300 })
                .exec(this.el);
        },
        dismiss() {
            this.js()
                .transition("flash-out", { time: 200 })
                .hide()
                .exec(this.el);
        },
    },
};
```

### Directly from JavaScript

```javascript
// Any time, anywhere in your JS:
await window.djust.js
    .show("#modal")
    .addClass("active", { to: "#overlay" })
    .exec();
```

---

## Browser-local state

Declare a scope and its initial values with `data-dj-local`. A command updates
one key in the nearest scope. Each bound element derives its own presentation
attribute from that key.

```html
<section data-dj-local='{"open":false}'>
  <button type="button" aria-controls="options" aria-expanded="false"
          dj-click='[["toggle_local",{"key":"open"}]]'
          data-dj-local-bind='{"aria-expanded":"open"}'>Options</button>
  <div id="options" hidden data-dj-local-bind='{"hidden":["not","open"]}'>
    The server renders this content.
  </div>
</section>
```

- Use a boolean key or `["not","key"]` for booleans. Use
  `["eq","key","value"]` and `["ne","key","value"]` for strings.
- Bind `hidden`, `aria-pressed`, `aria-expanded`, or `aria-selected`.
  Render the matching initial attributes so the markup works before hydration.
- Keep each JSON declaration within 2 KiB. Use up to 16 keys per scope.
  Keys start with a lowercase letter and use up to 32 lowercase letters, digits, or underscores.
- Use `set_local` with a key and a value of its declared type. Use `toggle_local`
  with a boolean key. In a Python chain, use `JS.set_local(key, value)` or
  `JS.toggle_local(key)`.
- Place a scope within its LiveView. A stable scope keeps its values when the
  server updates it or replaces a bound element. A fresh scope starts from its declaration.
- Add `data-dj-tab-activation="auto"` to a `role="tablist"` when its tab
  commands are immediate. Arrow keys, Home, and End move focus and activate
  the next tab. Each tab still needs its ARIA markup and click command.

### Optimistic writes

Add `optimistic` to a local write to show the result of a server event before
the server answers. The write is a guess about the next `push` in the same chain.

```html
<section data-dj-local='{"liked":{{ post.liked|yesno:"true,false" }}}'>
  <button type="button" aria-pressed="{{ post.liked|yesno:'true,false' }}"
          data-dj-local-bind='{"aria-pressed":"liked"}'
          dj-click='[["toggle_local",{"key":"liked","optimistic":true}],["push",{"event":"toggle_like"}]]'>
    Like
  </button>
</section>
```

In a Python chain, use
`JS.toggle_local("liked", optimistic=True).push("toggle_like")`. `set_local`
takes the same argument.

- **When the server answers**, the key shows the value in `data-dj-local`. Render
  that value from the state your handler changes, as above. A handler that
  refuses the change leaves the state alone, and the guess disappears.
- **When the event fails**, the value from before the guess comes back. That
  covers a server error, a refusal, a rate limit, a lost connection, and no
  answer within 10 seconds. An answer that arrives later still counts.
- **While `start_async()` or `@background` work runs**, the guess stays until the
  work ends. The key then shows the declared value, also when the work failed.
- Several guesses for one key can wait at once. The latest one shows, and each
  is settled by its own answer.
- When `data-dj-local` changes, every key in that scope starts again from its
  declaration. Give values that only the browser owns, such as an open menu, a
  scope of their own.

An undone guess fires `djust:local-rollback` on the scope element. It bubbles,
and `event.detail` has the `key` and a `reason`: `error`, `rejected`,
`rate_limited`, `disconnected`, `cancelled` or `timeout`. It does not fire when
the handler answered and kept the old value, because the handler can say why. A
failure inside background work does not fire it either. Catch the exception in
the callback, or define `handle_async_result()`, and show the message from there.

```javascript
document.addEventListener('djust:local-rollback', (event) => {
    if (event.detail.reason === 'cancelled') return;
    document.querySelector('#status').textContent = 'Not saved. Try again.';
});
```

A rollback changes the page only. The event may have reached the server, for
example when the connection dropped before the answer.

### Optimistic list mutations

Use `JS.optimistic_append`, `JS.optimistic_prepend`, and `JS.optimistic_remove`
(or `djust.js.optimisticAppend`, `optimisticPrepend`, `optimisticRemove` in JS)
to update lists immediately before the server responds, with automatic VDOM
reconciliation and rollback on failure.

```python
from djust import LiveView, state
from djust.decorators import event_handler
from djust.js import JS


class TaskBoardView(LiveView):
    template_name = "tasks/board.html"
    tasks = state(default_factory=list, persist="server")

    def mount(self, request, **kwargs):
        self.add_task_cmd = JS.optimistic_append(
            "#task-list",
            template="#task-row-tpl",
            fields={"title": "#task-title", "badge": "Saving..."},
            clear_input=True,
        ).push("create_task")
        self.remove_task_cmd = JS.optimistic_remove(closest="li").push("delete_task")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(add_task_cmd=self.add_task_cmd, remove_task_cmd=self.remove_task_cmd)
        return context

    @event_handler()
    def create_task(self, title: str) -> None:
        self.tasks = [*self.tasks, {"id": len(self.tasks) + 1, "title": title}]

    @event_handler()
    def delete_task(self, task_id: int) -> None:
        self.tasks = [t for t in self.tasks if t["id"] != task_id]
```

```html
<template id="task-row-tpl">
  <li class="task-row">
    <span data-dj-optimistic-field="title"></span>
    <em data-dj-optimistic-field="badge"></em>
  </li>
</template>

<ul id="task-list">
  {% for task in tasks %}
  <li data-key="{{ task.id }}">
    {{ task.title }}
    <button type="button" dj-click="{{ remove_task_cmd }}" dj-value-task-id="{{ task.id }}">Delete</button>
  </li>
  {% endfor %}
</ul>

<form dj-submit="{{ add_task_cmd }}">
  {% csrf_token %}
  <input id="task-title" name="title" required>
  <button type="submit">Add task</button>
</form>
```

How reconciliation and rollback work:

- **Pending styling**: inserted elements receive `.dj-optimistic-pending`,
  `data-dj-optimistic-pending="append|prepend"`, and `aria-busy="true"`.
  Removed elements are hidden in place (`hidden`, `aria-hidden="true"`,
  `data-dj-optimistic-pending="remove"`, and `pending_class`) so VDOM child
  indices remain aligned while the server processes the event.
- **Safe templating**: `<template>` slots marked with `data-dj-optimistic-field`
  are always populated via `textContent` (never `innerHTML`), and tag/attribute
  names are allowlisted on both server and client.
- **Clean confirmation**: before server VDOM patches apply, in-flight optimistic
  inserts are detached temporarily so child indices match the server's baseline
  DOM. When the paired `push` confirms, the pending node is removed and the
  server-rendered row takes its place; other still-in-flight inserts stay visible.
- **Automatic rollback**: on server error, validation refusal, rate limit,
  timeout (10 seconds), lost connection, or a chain without a `push`, inserted
  pending nodes are removed, any inputs cleared by `clear_input=True` are
  restored, removed elements become visible again, and a bubbling
  `djust:optimistic-rollback` `CustomEvent` fires with
  `detail: { op, reason }`.

```javascript
document.addEventListener('djust:optimistic-rollback', (event) => {
    const { op, reason } = event.detail;
    if (reason === 'cancelled') return;
    document.querySelector('#status').textContent = `Action (${op}) failed: ${reason}`;
});
```

### Limits of local state

Local commands stay in the browser. Use an explicit server event for a server
action, and keep access control on the server. Any panel rendered into the page
is already present in the browser.

Use `manage.py check --tag djust` for literal declaration checks and
`manage.py djust_audit --json` for source locations, sinks, and explicit server
events. For a Django template variable inside a double-quoted JSON string, use
`"{{ value|escapejs }}"` within the single-quoted HTML attribute. Verify
computed declarations against the rendered page.

## Targeting: `to`, `inner`, `closest`

Every command accepts **at most one** of these three target kwargs. If you omit all three, the command targets the element that fired the event.

| Target | Meaning | Python | JS |
|--------|---------|--------|----|
| `to` | Absolute `document.querySelectorAll` | `JS.show(to="#modal")` | `js.show("#modal", {to: "#modal"})` |
| `inner` | Scoped to the origin element's descendants | `JS.add_class("big", inner=".title")` | `js.addClass("big", {inner: ".title"})` |
| `closest` | Walk up from the origin | `JS.hide(closest=".modal")` | `js.hide(undefined, {closest: ".modal"})` |
| *(none)* | The origin element itself | `JS.add_class("ripple")` | `js.addClass("ripple")` |

### Why `closest` is so useful

A "close" button inside a modal usually wants to hide **the modal**, not itself. Without scoped targets, every modal needed a unique ID:

```python
# Old way — fragile, every modal needs its own chain and a unique id
self.close_modal_42 = JS.hide(to="#modal-42")
```

```html
<div id="modal-42">
    <button dj-click="{{ close_modal_42 }}">Close</button>
</div>
```

With `closest`:

```python
# New way — one chain works in every modal
self.close_modal = JS.hide(closest=".modal")
```

```html
<div class="modal">
    <button dj-click="{{ close_modal }}">Close</button>
</div>
```

Chains are always built in Python and referenced as plain variables. Template
syntax cannot call a method with arguments, so `{{ JS.hide(closest='.modal') }}`
fails to parse.

Drop the same `<button>` into every modal in the app. Zero per-instance configuration.

### `inner` for scoped children

`inner` is the mirror image: select within the trigger element's subtree.

```python
self.highlight_title = JS.add_class("highlight", inner=".title")
```

```html
<div class="card">
    <h2 class="title">Report</h2>
    <button dj-click="{{ highlight_title }}">
        Highlight title
    </button>
</div>
```

Clicking the button adds `highlight` to the `.title` inside the same card — no ID needed.

---

## Custom commands

The eleven built-ins cover the common cases; `JS.ext` opens the command set
for anything else — scroll, clipboard, a third-party library call. Register
the implementation once in your own static JS, then chain it from Python
like a built-in:

```javascript
// static/app.js — loaded normally (no build step, CSP-safe: no eval)
window.djust.commands.register('scroll_to', (targets, args) => {
    targets.forEach(el =>
        el.scrollIntoView({ behavior: args.smooth ? 'smooth' : 'auto' })
    );
});
```

```python
# views.py
self.jump = JS.ext.scroll_to(to="#top", smooth=True).add_class("flash", to="#header")
```

```html
<button dj-click="{{ jump }}">Back to top</button>
```

The implementation receives `(targets, args, originEl)`: `targets` is the
resolved element list (the same `to=` / `inner=` / `closest=` rules as
built-ins — omit all three and it's the element that fired the event), and a
returned Promise is awaited before the next op in the chain runs.

Rules worth knowing:

- **Names are namespaced.** Ops serialize as `ext.scroll_to`, so a future
  djust built-in can never collide with your command. Registering a name
  that *is* a built-in (`register('show', …)`) throws immediately.
- **Typos fail loud in dev.** Invoking an unregistered command shows the
  DEBUG error overlay with a did-you-mean suggestion (and `console.error`
  in production). Built-in typos on the Python side still raise
  `AttributeError` at mount — `JS.ext` does not loosen the built-in surface.
- **JS-side chains** use the explicit form: `djust.js.ext('scroll_to', {to: '#top'})`
  or mid-chain `this.js().hide('#m').ext('scroll_to', {to: '#top'}).exec(this.el)`.

### Recipes

#### Copy-to-clipboard with instant feedback

```javascript
// static/app.js — registered once
window.djust.commands.register('clipboard_copy', (targets, args) => {
    navigator.clipboard.writeText(args.text);
});
```

```python
# views.py — chain it with built-ins
self.copy_link = (JS.ext.clipboard_copy(text=self.share_url)
                    .add_class("copied")
                    .transition("pulse", time=400))
```

```html
<button dj-click="{{ copy_link }}">Copy link</button>
```

Click → text copied, button pulses — zero server involvement. Before custom
commands, this was a full `dj-hook` with lifecycle ceremony.

#### Optimistic UI: mix client ops with a server push

```python
# Close the modal INSTANTLY, celebrate, then tell the server — one attribute
self.place_order = (JS.hide("#checkout-modal")
                      .ext.confetti(particles=80)
                      .push("submit_order", value={"cart_id": self.cart_id}))
```

The modal disappears at click-time latency; `push` rides the normal event
pipeline, so debouncing, rate limiting, and the WebSocket/HTTP fallback all
apply unchanged.

#### Async commands are awaited in chain order

```javascript
window.djust.commands.register('fade_out', (targets) =>
    Promise.all(targets.map(el =>
        el.animate({opacity: [1, 0]}, 250).finished))
);
```

```python
# The fade COMPLETES before the row is hidden and the server is told
self.dismiss = (JS.ext.fade_out(closest=".notification")
                  .hide(closest=".notification")
                  .push("mark_read"))
```

A command that returns a Promise holds the rest of the chain until it
resolves. And because the targeting is `closest=`, this same button works in
every notification — no per-row IDs.

#### Drive a third-party library from Python

```javascript
window.djust.commands.register('chart_focus', (targets, args) => {
    targets.forEach(el => {
        const chart = Chart.getChart(el);
        chart.setActiveElements([{datasetIndex: 0, index: args.index}]);
        chart.update();
    });
});
```

```python
# A "Show me Q3" button highlights the chart point — no re-render
self.focus_q3 = JS.ext.chart_focus(to="#sales-chart", index=2)
```

The chart instance itself stays owned by a
[`dj-hook`](hooks#typed-values--targets) (with `dj-update="ignore"` keeping
the morph out of its DOM); the command is how Python *drives* it between
renders. Composed further:

```python
# CodeMirror "jump to error": cursor move + panel highlight + focus,
# expressed as one chainable, template-bindable value
self.jump_to_error = (JS.ext.editor_goto(to="#code-editor", line=self.error_line)
                        .add_class("has-error", to="#editor-panel")
                        .focus("#code-editor"))
```

---

## Command reference

### `show(selector=None, *, inner=None, closest=None, display=None)`

Unhide the target. Sets `element.style.display` to `display` (default: browser default, which restores the CSS rule) and removes the `hidden` attribute. Fires a `djust:show` CustomEvent on the target.

```python
JS.show("#modal")
JS.show(closest=".card", display="flex")
JS.show("#modal").transition("fade-in", to="#modal", time=300)
```

`show()` and `hide()` also accept `transition=` and `time=` keywords, but at 1.2.0rc10 the client ignores them. Chain `.transition(...)` as above to animate.

### `hide(selector=None, *, inner=None, closest=None)`

Set the target's `display` to `none`. Fires a `djust:hide` CustomEvent on the target.

```python
JS.hide("#modal")
JS.hide(closest=".modal")
```

### `toggle(selector=None, *, inner=None, closest=None, display=None)`

Flip between shown and hidden based on computed style. When showing, `display` sets the CSS value (e.g. `"flex"`).

```python
JS.toggle("#sidebar")
```

### `add_class(names, *, to=None, inner=None, closest=None)`

Add one or more space-separated CSS classes.

```python
JS.add_class("active", to="#overlay")
JS.add_class("active visible", to="#overlay")
```

### `remove_class(names, *, to=None, inner=None, closest=None)`

Remove one or more space-separated CSS classes.

```python
JS.remove_class("hidden", to="#panel")
```

### `transition(names, *, to=None, inner=None, closest=None, time=200)`

Add the given class(es), wait `time` ms, then remove them. This is the usual way to trigger a CSS transition:

```css
.fade-in { animation: fade 300ms ease-out; }
```

```python
JS.transition("fade-in", to="#modal", time=300)
```

### `set_attr(name, value, *, to=None, inner=None, closest=None)`

Set an HTML attribute.

```python
JS.set_attr("data-open", "true", to="#panel")
JS.set_attr("aria-expanded", "true", closest=".dropdown")
```

### `remove_attr(name, *, to=None, inner=None, closest=None)`

Remove an HTML attribute.

```python
JS.remove_attr("disabled", to="#submit-btn")
```

### `focus(selector=None, *, inner=None, closest=None)`

Move keyboard focus to the target.

```python
JS.focus("#search-input")
```

### `dispatch(event, *, to=None, inner=None, closest=None, detail=None, bubbles=True)`

Fire a `CustomEvent` on the target. Third-party libraries (autocomplete widgets, rich-text editors, charts) that listen for `input`/`change`/`submit`/custom events can be kicked into action this way:

```python
JS.dispatch("chart:refresh", to="#sales-chart", detail={"range": "7d"})
```

### `push(event, *, value=None, target=None, page_loading=False)`

The escape hatch: send a server event as part of a chain. Mix optimistic DOM updates with server round-trips in a single handler:

```python
# Close the modal optimistically, then save on the server.
save_and_close = (
    JS.push("save_draft", value={"id": 42})
      .hide("#modal")
      .remove_class("open", to="#overlay")
)
```

Set `page_loading=True` to show the top-of-page loading bar (`#djust-page-loading-bar`) and add `djust-navigating` to `[dj-root]` while the event is in flight. This bridges per-event scoped loading and the page-level progress indicator.

The bar finishes when the pushed event completes. (Before 1.2.1 it stuck at about 90%; #2965.)

```python
JS.push("generate_report", page_loading=True)
```

---

## Chaining and reuse

Every chain method returns a **new** `JSChain` — chains are immutable. This lets you reuse a base chain across multiple call sites without cross-contamination:

```python
base_reset = JS.remove_class("error", to="#input").remove_class("hint-visible", to="#hint")

reset_and_refocus = base_reset.focus("#input")
reset_and_notify = base_reset.dispatch("form:reset")
```

`base_reset` still has exactly two ops. `reset_and_refocus` has three. `reset_and_notify` has three. No state leaks between them.

### Pure JS chains

From JavaScript, the same fluent API is available as `window.djust.js`:

```javascript
const chain = window.djust.js
    .show("#modal")
    .addClass("open", { to: "#overlay" })
    .focus("#modal-title");

await chain.exec();
```

You can also build a raw empty chain with `djust.js.chain()` and add ops conditionally:

```javascript
let js = window.djust.js.chain().hide("#modal");
if (shouldReset) js = js.removeClass("error", { to: "#form" });
await js.exec();
```

---

## Backwards compatibility with `dj-click="handler_name"`

The `dj-click` and `dj-submit` bindings detect whether their value is a JSON command list (`[[...]]`) or a plain handler name, and dispatch accordingly. On `dj-submit`, form field values are captured before the chain runs (so `optimistic_append(..., clear_input=True)` clears the input immediately while the paired `push` still sends the captured fields through strict contract binding). Other event attributes (`dj-change`, `dj-input`, …) do not interpret chains; use `dj-click`, `dj-submit`, a hook's `this.js()`, or `push_commands` for those. **Existing code continues to work unchanged** — you only opt into JS Commands by assigning a chain.

```html
<!-- Plain handler — sends an event to the server. Same as before. -->
<button dj-click="save_draft">Save</button>

<!-- Chain — runs locally. In mount(): self.close = JS.hide("#modal") -->
<button dj-click="{{ close }}">Close</button>

<!-- Chain with a push — runs locally, then sends a server event.
     In mount(): self.save_and_close = JS.hide("#modal").push("saved") -->
<button dj-click="{{ save_and_close }}">Save & Close</button>
```

---

## When to reach for what

- **JS Commands (chains)** — UI state the server does not care about. Modals, accordions, dropdowns, toasts, CSS class toggles, optimistic loading states. The fastest path, no round-trip latency.
- **Plain event handlers** — whenever the server needs to know. Form submissions, searches, selections, anything that mutates persistent state.
- **Hooks (`dj-hook`)** — stateful client-side integrations with third-party JS libraries (charts, editors, maps).

Chains are for **fast, declarative DOM work**. For anything that needs JavaScript state (timers, event listeners, library instances), use a hook and call `this.js()` from inside it.

---

## See also

- [Event handlers](../core-concepts/events.md) — the `@event_handler` decorator reference
- [Hooks](hooks.md) — client-side `dj-hook` integration
- [`dj-paste`](dj-paste.md) — paste event handling that pairs well with JS Commands for optimistic UI
