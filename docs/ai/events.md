# Event Handlers

All handlers require the `@event_handler()` decorator. `manage.py check` compares each template binding with its handler (`djust.T019`–`T022`).

Strict is the default parameter policy (ADR-036, #4189):
- Closed, annotated signatures are the contract; `**kwargs` is not required.
- Pass arguments with `dj-value-*` only (never `data-*` or `dj-params`); no type suffix is needed.
- The browser sends a generated value (`value`/`field` for input/change, form fields and the pressed submit button's `name=value` for submit, `key`/`code` for keyboard) only when the handler declares that parameter name or a `**` catch-all.
- A `dj-value-*` name colliding with a generated name is rejected. `_target` is never sent: use `field` or `dj-value-*`.
- Invalid input is rejected before the handler runs, so don't add defaults just to survive malformed events.
- Handlers can annotate a single structured payload parameter with a `@dataclass`, `TypedDict`, or concrete Django `Form` (explicit `fields`, never `fields="__all__"`): `<form dj-submit="handler">` automatically packs matching inputs into that payload, and refusals return structured per-field errors in `validation_details["field_errors"]` across WebSocket, SSE, and HTTP fallback.
- `dj-submit` also accepts `JS` command chains (for example `JS.optimistic_append("#list", from_input="#title", clear_input=True).push("create_task")`), capturing form values before optimistic DOM mutations and rolling back automatically on error, rate limit, timeout, or disconnect (`djust:optimistic-rollback`).

<!-- djust-example: ai-item-view scenario=strict-policy -->
```python
from djust import LiveView, state
from djust.decorators import event_handler


class ItemView(LiveView):
    template_name = "items/list.html"
    selected_id = state(0)
    query = state("")

    @event_handler(parameter_policy="strict")
    def select_item(self, item_id: int, active: bool = False) -> None:
        self.selected_id = item_id  # still authorize the record before using it

    @event_handler(parameter_policy="strict")
    def search(self, value: str) -> None:
        self.query = value
```

```html
<button dj-click="select_item" dj-value-item-id="{{ item.id }}" dj-value-active="true">Select</button>
<input name="q" dj-input="search" value="{{ query }}">
```

Legacy policy:

A repeated field name on `dj-submit`, and `dj-change`/`dj-input` on a group of same-named checkboxes or a `<select multiple>`, arrive as a list: read `value` as a list, or give the boxes distinct names.

<!-- djust-example: skip -- handler fragments with no view class; import-checked by scripts/check-doc-snippets.py -->
```python
from djust.decorators import event_handler, debounce, throttle

# Input/change: parameter MUST be named `value`
@event_handler()
def search(self, value: str = ""):
    self.query = value
    self._refresh()

# Button with an argument: dj-value-item-id="5" -> item_id=5
@event_handler()
def delete(self, item_id: int = 0):
    Item.objects.filter(id=item_id).delete()
    self._refresh()

# Form submission: fields arrive as kwargs
@event_handler()
def save(self, **form_data):
    name = form_data.get("name")

# Debounce — the client waits 0.5s after the last keystroke, then sends once
@event_handler()
@debounce(wait=0.5)
def search(self, value: str = ""):
    self.query = value
    self._refresh()

# Throttle — the client sends at most once per second
@event_handler()
@throttle(interval=1.0)
def on_scroll(self, position: int = 0):
    self.scroll_pos = position
```

Template bindings:
```html
<button dj-click="delete" dj-value-item-id="{{ item.id }}">Delete</button>
<input dj-input="search" value="{{ query }}" />
<select dj-change="filter"><option value="all">All</option></select>
<form dj-submit="save">{% csrf_token %}<button type="submit">Save</button></form>
```

Rules:
- `value` is the magic parameter name for `dj-input`/`dj-change` events
- Give a parameter a default when a binding may omit it
- `dj-value-*` attributes are converted: `dj-value-item-id="5"` -> `item_id=5`
- Type hints enable automatic coercion: `item_id: int` converts `"5"` to `5`
