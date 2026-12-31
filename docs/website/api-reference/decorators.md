# Decorators API Reference

> **`@optimistic` and `@client_state` were removed in djust 2.0 (#4006).**
> They recorded handler metadata that nothing in the shipped client read, so a
> decorated handler behaved exactly like an undecorated one. Delete them; see
> the [2.0 migration guide](../guides/migrating-to-2.0.md#python-names).
>
> `@debounce` and `@throttle` ARE implemented (#2656) — the client gate is
> `static/djust/src/05-handler-rate-limit.ts`, configured from the mount
> frame's `handler_config`.


```python
from djust.decorators import (
    event_handler,
    debounce,
    throttle,
    cache,
    permission_required,
    rate_limit,
    background,
    server_function,
    push_handler,
)
```

The module also exports `state`, `computed` and `on_mount`, which are covered in their own guides.

---

## `@event_handler`

Mark a method as callable from the client. **Required** on all event handlers — djust blocks any unmarked method for security.

```python
@event_handler(params=None, description="", coerce_types=True, expose_api=False, serialize=None)
def handle_event(self):
    ...
```

**Parameters:**

- `params` (`list[str]`, optional) — Explicit list of allowed parameter names. Defaults to auto-extraction from the function signature.
- `description` (`str`) — Human-readable description shown in the debug panel. Defaults to the method docstring.
- `coerce_types` (`bool`, default `True`) — Automatically coerce string values from `data-*` attributes to the expected types based on type hints (`"5"` → `5` for `int`).
- `expose_api` (`bool`, default `False`) — Also expose the handler as an HTTP API endpoint at `POST /djust/api/<view_slug>/<handler_name>/`, with the same validation, permissions and rate limiting. On that transport the handler's return value is the response body.
- `serialize` (callable or method name, optional) — Override the HTTP API response shape. HTTP only; requires `expose_api=True` (otherwise `TypeError` at decoration time).

**Usage:**

```python
# Simple — no arguments
@event_handler()
def increment(self):
    self.count += 1

# With type coercion (item_id="5" → item_id=5)
@event_handler()
def delete(self, item_id: int = 0):
    Item.objects.filter(pk=item_id).delete()

# Input/change: parameter must be named 'value'
@event_handler()
def search(self, value: str = ""):
    self.query = value

# Form submit: named fields arrive as kwargs
@event_handler()
def save_form(self, name: str = "", email: str = ""):
    User.objects.create(name=name, email=email)

# Disable type coercion to receive raw strings
@event_handler(coerce_types=False)
def raw_handler(self, value: str = ""):
    # value is always a string, not coerced
    pass
```

**Rules:**

- Declare the parameters the binding sends; `manage.py check` reports a mismatch (`djust.T020`)
- `parameter_policy="strict"` is accepted and does nothing: strict is the only policy, and `parameter_policy="legacy"` is refused
- Give a parameter a default when a binding may omit it
- `value` is the magic parameter name for `dj-input` and `dj-change` events
- `data-item-id` does not become an argument; `dj-value-item-id` does (kebab-case → snake_case: `item_id`)

---

## `@debounce`

Debounce the handler on the client. The browser delays the SEND until `wait` seconds after the last event, so a burst of keystrokes reaches the server as one event carrying the last payload. When another control calls the same handler, the waiting event is sent first instead of being replaced. Implemented in `static/djust/src/05-handler-rate-limit.ts`; the config rides the mount frame as `handler_config`.

```python
@event_handler()
@debounce(wait=0.3, max_wait=None)
def search(self, value: str = ""):
    ...
```

**Parameters:**

- `wait` (`float`) — Seconds to wait after the last event before firing. Default `0.3`.
- `max_wait` (`float | None`) — Upper bound on the total delay, measured from the FIRST event of the burst, so a user who never pauses still gets a send. Default `None` (unlimited).

**Usage:**

```python
@event_handler()
@debounce(wait=0.5)
def search(self, value: str = ""):
    """Fires 500ms after the user stops typing."""
    self.results = Product.objects.filter(name__icontains=value)

@event_handler()
@debounce(wait=0.3, max_wait=2.0)
def autosave(self, content: str = ""):
    """Fires 300ms after last change, but always fires within 2 seconds."""
    self.draft = content
```

By convention it is applied **inside** `@event_handler()` (closer to the function); since it only records metadata, the order does not change its behaviour.

---

## `@throttle`

Cap how often the handler is SENT — at most once per `interval`. With both edges on (the default) the first event of a window goes immediately and everything inside the window collapses into one trailing send carrying the last payload. Useful for scroll, resize, or mouse-move events. When a handler carries both `@debounce` and `@throttle`, `@debounce` wins.

```python
@event_handler()
@throttle(interval=0.1, leading=True, trailing=True)
def on_scroll(self, position: int = 0):
    ...
```

**Parameters:**

- `interval` (`float`) — Minimum seconds between calls. Default `0.1`.
- `leading` (`bool`) — Fire on the first event. Default `True`.
- `trailing` (`bool`) — Fire on the last event after the interval. Default `True`.

**Usage:**

```python
@event_handler()
@throttle(interval=0.1)
def on_scroll(self, position: int = 0):
    """Fires at most 10 times/second."""
    self.scroll_pos = position
```

---

## `@cache`

Reuse a handler's result for a repeated call. The server keeps the attributes the handler assigned, and a call with the same key parameters puts them back instead of running the handler. The page is then rendered and patched as after any event.

```python
@event_handler()
@cache(ttl=60, key_params=None)
def search(self, value: str = ""):
    ...
```

**Parameters:**

- `ttl` (`int`) — How long a result is reused, in seconds. Default `60`.
- `key_params` (`list[str] | None`) — The parameters that tell two calls apart. Default: all of them.

**Usage:**

```python
@event_handler()
@cache(ttl=300, key_params=["value"])
def search(self, value: str = ""):
    """Results for "laptop" are reused for 5 minutes."""
    self.results = list(Product.objects.filter(name__icontains=value)[:20])
```

The results belong to one mounted view (WebSocket or SSE): nothing is shared between users or tabs, and a navigation, reload or reconnect starts empty. At most 50 are kept per view. Over the HTTP fallback the handler runs every time.

The handler runs again when the TTL is over, when an attribute it does not assign has changed since (it may have read it), or when the view wrote to the database.

It runs every time when it does more than assign attributes: it writes to the database or the session, pushes an event, redirects, or starts background work. A counter in the handler (`self.runs += 1`) counts its runs: a repeated call leaves it alone. Do not use `@cache` on a handler whose result depends on state it changes itself, such as `self.page += 1` followed by a query for that page.

A QuerySet may be queried again when the page is rendered, for example when the template reads a relation. Assign `list(...)` when the query is what you want to save.

Changed in 2.0.0rc11: until then the browser kept the first answer's patches and applied them again without asking the server, which showed wrong rows once the page had changed.

---

## Loading states

Loading indicators are **not a decorator**. They are declarative attributes on
the element that fires the event, so they need no handler code at all:

```html
<button dj-click="save" dj-loading.disable>Save</button>
<div dj-loading.show style="display:none">Saving...</div>
```

See [Loading States & Background Work](../guides/loading-states.md) for the
full set — `.show`, `.hide`, `.disable`, `.class`, and `.for` scoping.

---

## `@permission_required`

Check Django permissions before the handler executes. Returns an error if the user lacks the required permission(s).

```python
@event_handler()
@permission_required("myapp.can_delete")
def delete_item(self, item_id: int = 0):
    ...
```

**Parameters:**

- `perm` (`str | list[str]`) — Django permission string(s) (e.g., `"myapp.can_delete"`).

**Usage:**

```python
@event_handler()
@permission_required("myapp.can_delete")
def delete_item(self, item_id: int = 0):
    Item.objects.filter(pk=item_id).delete()

# Require multiple permissions (all must be satisfied)
@event_handler()
@permission_required(["myapp.can_edit", "myapp.can_publish"])
def publish(self):
    self.item.published = True
    self.item.save()
```

**Name collision with the view-level attribute.** `LiveView.permission_required` is also a class attribute (the permission checked at mount). Once a view assigns it, the name `permission_required` inside that class body is the string, not the decorator, and `@permission_required("...")` raises `TypeError: 'str' object is not callable` at import time. To use both in one view, import the decorator under another name, or spell it through its module:

```python
from djust import LiveView
from djust import decorators
from djust.decorators import event_handler
from djust.decorators import permission_required as require_permission


class BoardView(LiveView):
    login_required = True
    permission_required = "app.view_board"  # view-level: checked at mount

    @require_permission("app.add_decision")  # handler-level
    @event_handler()
    def decide(self): ...

    @decorators.permission_required("app.delete_decision")  # also fine
    @event_handler()
    def undo(self): ...
```

System check `djust.S009` follows the import, so both spellings count as a per-handler gate.

---

## `@background`

Run the entire event handler in a background thread after flushing current state. The view re-renders and sends patches when the handler completes.

```python
@event_handler()
@background
def generate_content(self):
    ...
```

No arguments — apply directly.

**Usage:**

```python
from djust.decorators import background

@event_handler
@background
def generate_content(self, prompt: str = ""):
    """Entire method runs in background thread."""
    try:
        self.content = call_llm(prompt)  # Long-running operation
    except Exception as e:
        self.error = str(e)
    finally:
        self.generating = False
```

**How it works:**

1. Current view state is flushed to client
2. Handler executes in background thread
3. View re-renders and sends patches when handler completes

Because the whole body runs in the background, state you set inside it is rendered only once, when the body finishes. A `self.generating = True` at the top of the body never reaches the client. To show progress, use `dj-loading.*` attributes on the triggering element, or set the flag in a normal handler and then call `self.start_async(...)` (see below).

The first response carries `async_pending: true`, so a `dj-loading.*` indicator on the triggering element stays on until the background work finishes and its result is rendered.

**Task naming and cancellation:**

The task name is automatically set to the handler's function name. Cancel via `self.cancel_async(name)`:

```python
@event_handler
@background
def long_operation(self):
    # Task name is "long_operation"
    ...

@event_handler
def cancel_operation(self):
    self.cancel_async("long_operation")
```

**Work that must finish: `@background(survive_disconnect=True)`**

By default the work is cancelled when the connection closes. With `survive_disconnect=True` it runs to completion after the user disconnects or navigates away (#4182); its result is then discarded, and setting declared state, `push_event()` or scheduling more work on the disposed view raises `ViewDisposedError`. `@background` and `@background()` keep the default. See [Work that must finish](../guides/loading-states.md#work-that-must-finish-survive_disconnecttrue).

```python
@event_handler
@background(survive_disconnect=True)
def charge(self, order_id: int = 0):
    Payment.objects.charge(order_id)
```

**Combining with other decorators:**

```python
@event_handler
@debounce(wait=0.5)
@background
def auto_save(self):
    # Debounced and runs in background
    self.save_draft()
```

**When to use `@background` vs `start_async()`:**

- Use `@background` when the **entire handler** should run in background
- Use `self.start_async(callback)` when you need to update state **before** starting background work, or need multiple concurrent tasks with different names

See also: [Loading States & Background Work guide](../guides/loading-states.md)

---

## `@rate_limit`

Rate-limit a handler on the server with a per-handler token bucket. When the limit is exceeded, the event is dropped and the client is warned.

```python
@event_handler()
@rate_limit(rate=10, burst=5)
def expensive_operation(self):
    ...
```

**Parameters:**

- `rate` (`float`) — Tokens per second (sustained rate). Default `10`.
- `burst` (`int`) — Maximum burst capacity. Default `5`.
- `on_exceed` (`"disconnect"` or `"drop"`) — What a rejection costs the connection. Default `"disconnect"`: each rejection counts toward the connection's warning budget (`DJUST_CONFIG["rate_limit"]["max_warnings"]`, default 3), and at the limit djust closes the WebSocket with code 4429 and puts the client IP on a reconnect cooldown. `"drop"` only drops the event and warns the client, so a quick honest burst never disconnects anyone. The connection's global per-message limit still disconnects a flood in either mode.

**Usage:**

```python
@rate_limit(rate=5, burst=3)
@event_handler()
def expensive_operation(self):
    ...

@rate_limit(rate=2, burst=4, on_exceed="drop")
@event_handler()
def emote(self):
    ...
```

---

## `@server_function`

Mark a method as a same-origin browser RPC target. The client calls it with `await djust.call('<view_slug>', '<method_name>', {params})` and receives its JSON-serialized return value, with no re-render. It cannot be combined with `@event_handler`.

```python
@server_function
def search(self, q: str = "") -> list[dict]:
    return [{"id": p.id, "name": p.name} for p in Product.objects.filter(name__icontains=q)[:10]]
```

---

## `@push_handler`

Mark a method that only server push may call. `push_to_view(..., handler="name")` reaches it under any name, and a browser event naming it is refused on every transport, with the same response as a method that does not exist.

```python
@push_handler
def refresh_room(self, room: str = "", **kwargs):
    self.rooms = load_rooms(room)
```

It is not an event handler. It cannot be combined with `@event_handler` or `@server_function`, nor with `@permission_required`, `@rate_limit`, `@debounce`, `@throttle` or `@cache` (`TypeError` at decoration time): server push enforces none of those, so on a push handler they would do nothing and look like protection. Check authorization inside the handler. `@background` is allowed.

**The marker is inherited by overrides.** If any class in the MRO defines the name with `@push_handler`, an override or a shadowing method without the marker is still push-only, so forgetting it fails closed. `djust.V021` reports the override; re-apply `@push_handler` to silence it. Adding `@event_handler` to such an override does not make it browser-callable (V021 warns).

It may sit above or below `@staticmethod` / `@classmethod`. Put it topmost among ordinary decorators: a third-party wrapper that skips `functools.wraps` and sits above it hides the marker on the wrapper (the name-level rule above still covers the name when another class in the MRO marks it). See [Server Push](../advanced/server-push.md#handlers-only-the-server-may-call-push_handler).

---

## Decorator Composition

Decorators compose — apply multiple to one handler:

```python
@event_handler()   # registers the handler
@debounce(0.5)     # wait for typing to stop
@cache(ttl=60)     # reuse the result of a repeated call
def search(self, value: str = ""):
    self.results = Product.objects.filter(name__icontains=value)
```

`@debounce`, `@throttle` and `@cache` only record metadata (the client reads the first two, the server the third), so their order is not significant. `@background` is the only one that wraps the handler at runtime.

---

## See Also

- [Events guide](../core-concepts/events.md) — event binding in templates
- [State Management](../state/index.md) — higher-level patterns
- [LiveView API](./liveview.md)
