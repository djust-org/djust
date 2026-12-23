---
title: Large Lists — Virtual Scrolling & Infinite Feed
description: Render 100K-row tables at 60fps and wire bidirectional infinite scroll with dj-virtual, dj-viewport-top, dj-viewport-bottom, and stream `limit`.
---

# Large Lists

djust ships two complementary primitives for data-heavy UI:

| Attribute | Purpose | DOM cost |
|-----------|---------|----------|
| `dj-virtual` | Windowed rendering — only the visible slice is in the DOM | Fixed: ~visible-plus-overscan items |
| `dj-viewport-top` / `dj-viewport-bottom` | Fire a server event when the first/last child scrolls into view | IntersectionObserver (no polling) |
| Stream `limit=N` | Cap DOM growth for append-only feeds | At most `N` rows |

Use `dj-virtual` when the server knows the full list (or a large slice) and you need steady 60fps scroll on 1K-100K rows. Use `dj-viewport-*` + stream `limit` for chat, log viewers, and activity feeds that load data on-demand.

## `dj-virtual` — Windowed lists

```html
<div dj-virtual="rows"
     dj-virtual-item-height="48"
     dj-virtual-overscan="5"
     style="height: 600px; overflow: auto;">
  {% for row in rows %}
    <div id="row-{{ row.id }}" class="row">{{ row.label }}</div>
  {% endfor %}
</div>
```

Required attributes:

- **`dj-virtual="<var_name>"`** — marker; the value is informational (kept for parity with Phoenix conventions).
- **A height mode — pick one:**
  - **`dj-virtual-item-height="<px>"`** — fixed pixel height per row; every item must render at this height.
  - **`dj-virtual-variable-height`** — variable heights, measured with `ResizeObserver`.
- The container must have a **fixed CSS height** and **`overflow: auto`**.

Optional:

- **`dj-virtual-overscan="<N>"`** — extra rows rendered above/below the viewport. Default `3`. Set higher (e.g. `10`) for smoother scroll on slow devices; lower to save DOM.
- **`dj-virtual-estimated-height="<px>"`** — variable mode only: baseline height for items not yet measured. Default `50`.
- **`dj-virtual-key-attr="<attr>"`** — variable mode only: the item attribute used as the height-cache key, so cached heights follow their item when the list reorders. Default `data-key`; items without it fall back to their index.

### How it works

1. On mount, djust snapshots the pre-rendered children as the **item pool**.
2. An inner **shell** is injected, positioned with `transform: translateY(start * itemHeight)`. A sibling **spacer** sets `height = total * itemHeight` so the native scrollbar length is correct.
3. On `scroll` (RAF-batched — one update per frame, 60fps-aligned), djust computes `visibleStart`/`visibleEnd` and re-attaches the slice into the shell. Element identity is preserved, so `dj-hook` mounts stay stable across scrolls.
4. VDOM morphs that re-render the container call `djust.refreshVirtualList(container)` via `reinitAfterDOMUpdate`.

### Layout contract

`dj-virtual` sets its own CSS on the injected wrapper elements — you should not need to add any:

- The **shell** is `position: absolute; top/left/right: 0` — taken fully out of flow so **only the spacer** contributes to `container.scrollHeight`. (A `position: relative` shell double-counts its own rendered rows against the spacer and leaves dead space past the last item.)
- The **spacer** is `flex-shrink: 0` so its explicit `height` is honored even when the container is a `display: flex` item — a flex item's default `flex-shrink: 1` otherwise crushes it to `offsetHeight: 0` and the list silently never scrolls.

Because the shell is absolutely positioned, the container is made a positioned ancestor (`position: relative` if it was `static`). One host-page caveat: if your container is itself a flex item relying on `align-items: stretch` for its cross-axis size, note that after this change the only remaining in-flow child is the 1px-wide spacer — give the container an explicit width/height (or `flex-shrink: 0` / `min-height: 0`) rather than relying on stretch from its virtualized content.

### Server-driven re-renders & live data

`dj-virtual` is **self-healing** across server-driven re-renders (djust ≥ 1.1.0-5). The server always renders the full `{% for %}` list (it has no notion of client-side virtualization), so a re-render can replace the container's children back to the raw list, or append a new row outside the shell. djust now reconciles both automatically after every VDOM morph:

- **Full re-render** (the container's children reverted to the raw list): the managed shell/spacer are detected as clobbered and the container is transparently re-virtualized against the fresh children — no manual `teardownVirtualList` + re-init needed.
- **Appended row** (e.g. a new chat message landing outside the wrapper): the loose element is absorbed into the item pool (at the tail) so it renders inside the shell and receives subsequent patches, instead of leaking as a stray sibling.

Scope note: the client-side *absorb* fallback is **append-only** (a loose row lands at the tail — correct for chat/feeds). Keyed mid-list inserts, removals and reorders no longer rely on it: since 1.1.0 the differ is `dj-virtual`-aware and emits keyed splice ops, so a server-side insert at position 5 lands at position 5 rather than the tail (always on; 2.0 removed the `virtual_keyed_ops` opt-out). Finalize-patch landing for an item scrolled OUT of the current window is still open. For explicit control you can still set `container.__djVirtualItems` to an array of `HTMLElement` before `refreshVirtualList` to replace the pool wholesale.

### Limitations

- **No horizontal virtualization** — columns render fully. Keep column count modest.
- **Keyboard navigation** across the virtual boundary is application-controlled; plumb `scrollIntoView()` calls on focus if you need tab-through-row behavior.

### JS API

| Function | Purpose |
|----------|---------|
| `djust.initVirtualLists(root)` | Scan `root` for `[dj-virtual]` containers and set up observers. Called automatically at mount and after VDOM patches. |
| `djust.refreshVirtualList(container)` | Force a repaint. If `container.__djVirtualItems` is set to an array of `HTMLElement`, replaces the item pool. |
| `djust.teardownVirtualList(container)` | Disconnect observers (test helper). |

## `dj-viewport-top` / `dj-viewport-bottom` — Infinite scroll

Phoenix 1.0 parity. Fire a server event when the first or last child of a stream container enters the viewport:

```html
<div dj-stream="messages"
     dj-viewport-top="load_older"
     dj-viewport-bottom="load_newer"
     dj-viewport-threshold="0.1">
  {% for msg in streams.messages %}
    <div id="messages-{{ msg.id }}">{{ msg.content }}</div>
  {% endfor %}
</div>
```

Attributes:

- **`dj-viewport-top="event_name"`** — fire `event_name` once when the first child intersects the viewport.
- **`dj-viewport-bottom="event_name"`** — same for the last child.
- **`dj-viewport-threshold="0.1"`** — IntersectionObserver threshold, 0 – 1. Default `0.1` (10% visible).

### Firing semantics

- **Once per entry.** After fire, the sentinel child gets `data-dj-viewport-fired="true"` so scroll oscillation won't re-fire.
- **Re-arm** by calling `djust.resetViewport(container)` from a hook, or — more idiomatically — by **replacing the sentinel child** (for example when a re-render inserts new items at that edge).

### Event format

```js
container.addEventListener('djust:viewport', (e) => {
    console.log(e.detail); // { event: "load_older", edge: "top", target: <container> }
});
```

The named event is also sent to the server via `window.djust.handleEvent(event, { edge })`, over whichever transport is active (WebSocket, SSE or HTTP). It carries no component or child context, so it runs on the page's view even when the element sits inside a component or a `{% live_render %}` child, and the browser follows that view's handler contract (#4225). A handler under the strict parameter policy receives `edge` only when it declares it, plus the container's `dj-value-*` arguments.

## Stream `limit` — Cap DOM growth

Bidirectional infinite scroll is only useful if the DOM doesn't grow unbounded. The server-side `stream()` method takes a `limit=N` kwarg that prunes the stream after inserts: the stream keeps at most `N` items, and the next render removes the pruned rows from the page. (Before 1.2.1 the cap never reached the page; #2964.)

```python
from djust import LiveView
from djust.decorators import event_handler

class ChatView(LiveView):
    template_name = "chat.html"

    def mount(self, request, **kwargs):
        self.stream("messages", Message.recent(50), limit=50)

    @event_handler
    def load_older(self):
        older = Message.before(self.oldest_id, 50)
        self.stream("messages", older, at=0, limit=50)  # prepends; prunes bottom

    @event_handler
    def load_newer(self):
        newer = Message.after(self.newest_id, 50)
        self.stream("messages", newer, limit=50)  # appends; prunes top
```

Rules:

- **`at=-1`** (default — append) + `limit=N` → prunes from the **top**.
- **`at=0`** (prepend) + `limit=N` → prunes from the **bottom**.
- Explicit control via `self.stream_prune(name, limit=N, edge="top")` / `edge="bottom"`.

The prune applies to the stream's items on the server, so the page follows through the normal render and diff. A container that keeps rows the server no longer renders (`dj-update="append"`, used with `temporary_assigns`) is not capped this way.

### Handlers that only touch a stream

A handler whose only effect is a stream call renders like any other change:

```python
@event_handler
def new_message(self):
    self.stream_insert("messages", Message.latest())   # nothing else assigned
```

`stream_insert`, `stream_delete`, `stream_prune`, `stream_reset` and `stream()` with items each count as a change when they change a stream, so the page gets the row in the answer to that event. (Such a handler used to be answered with a no-op, and the row only appeared with the next render, caused by something else.) A call that changes nothing, such as a prune above the current size, a delete that matches no row, or a reset of an empty stream, still leaves the event a no-op, and so does an event that touches no stream. On a view that declares `temporary_assigns` the items are emptied after every render, so a `stream_delete` or `stream_prune` in a later event finds nothing to remove and is a no-op as well: the rows already on the page stay.

On a view that declares `temporary_assigns`, the stream items are emptied after every render, so give the stream container `id` and `dj-update="append"` too, and the stored rows stay while each new row is added after them (rows need an `id` too):

```html
<ul id="messages" dj-stream="messages" dj-update="append">
  {% for msg in streams.messages %}<li id="messages-{{ msg.id }}">{{ msg.content }}</li>{% endfor %}
</ul>
```

The server keeps every row of such a container in the page it diffs against, so that tree grows with each row added and each event costs a little more (about 1 ms with 200 rows, 15 ms with 8,000). Bound a feed that grows without end yourself; `temporary_assigns` does not.

The container is recognised by reading its body in the template for `streams` (or a `temporary_assigns` key), through an alias or an `{% include %}` too. What the scan sees through, its limits and the unsupported shapes are listed under [Temporary assigns for append-only lists](BEST_PRACTICES.md#4-temporary-assigns-for-append-only-lists). Know the failure mode: a container the scan cannot attribute to the stream (the stream read through a copy such as `list(...)`, or the container tag inside an included file) is re-rendered whole, and on a `temporary_assigns` view that means the page keeps only the latest render's rows and an unrelated event blanks the list. Keep the container tag and the `streams.<name>` loop in the same template.

## Composing the two

A chat app typically uses all three on one container:

```html
<div dj-stream="messages"
     dj-virtual="messages"
     dj-virtual-item-height="64"
     dj-viewport-top="load_older"
     style="height: 600px; overflow: auto;">
  {% for msg in streams.messages %}
    <div id="messages-{{ msg.id }}" class="msg">…</div>
  {% endfor %}
</div>
```

- `dj-virtual` keeps the DOM at ~15 children even with 500 messages in memory.
- `dj-viewport-top` fires `load_older` when the user scrolls to the beginning.
- Server responds with `self.stream("messages", older, at=0, limit=500)`, and `dj-virtual` re-renders automatically after the morph. The prune keeps the pool at 500 rows.

## Performance notes

- A list of model rows is cheapest when the template only loops over it and
  reads columns: `{% for o in orders %}{{ o.number }}{% endfor %}`. Then djust
  reads those columns once per row. `{% if orders %}` and `{{ orders|length }}`
  beside the loop are fine. Printing a whole row (`{{ o }}`), a method, a
  relation, a filtered loop (`orders|slice:":5"`) or a custom tag that is not
  djust's makes every value a call into Python, about twice the cost at 1,000
  rows.

- **RAF batching** — the scroll handler runs at most once per frame. A rapid fling will coalesce into ~60 repaints per second, not hundreds.
- **IntersectionObserver** does not poll — it uses browser layout events and is essentially free.
- **DOM identity** is preserved across scrolls for elements in the pool, so `dj-hook` mounts, attached event listeners, and `dj-model` bindings survive virtualization.
