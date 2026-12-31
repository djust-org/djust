---
title: "Debug Panel"
slug: debug-panel
section: advanced
order: 3
level: advanced
description: "Built-in developer debug panel for real-time event inspection, VDOM patch monitoring, and state debugging."
---

# Debug Panel

The djust Developer Debug Panel provides real-time introspection into your LiveView application. Monitor events, inspect VDOM patches, view state variables, and debug WebSocket messages -- all from a panel docked to an edge of your page.

## Enabling the Debug Panel

The panel is automatically enabled when Django's `DEBUG` mode is active:

```python
# settings.py
DEBUG = True   # Debug panel appears
DEBUG = False  # Debug panel hidden (zero overhead in production)
```

The panel only appears when `DEBUG = True`. Never deploy to production with DEBUG enabled, as it exposes internal application structure, variable values, and event logs.

### Turning the panel off in development

To keep DEBUG (and the rest of djust's dev tooling: `client-dev.js` hot reload,
toasts and the error overlay) without the panel, set `debug_panel` to `False`:

```python
# settings.py
DEBUG = True
DJUST_CONFIG = {"debug_panel": False}
```

The default is `True`, so the panel keeps loading whenever `DEBUG` is on. With
`False`, djust serves no `debug-panel.js` or `debug-panel.css`, no
`window.DJUST_DEBUG_INFO`, no toolbar button or icon, and no per-event `_debug`
payload on WebSocket or HTTP responses (which also saves the 2-5 ms per event it
costs to build), and `generate_sw` leaves `debug-panel.js` out of the precache
list. Only `False` turns it off. This helps a project whose development
Content-Security-Policy blocks the panel's icon and inline styles.

## Opening the Panel

- **Keyboard shortcut**: `Ctrl+Shift+D` (Windows/Linux) or `Cmd+Shift+D` (Mac)
- **Floating button**: Click the bug icon in the bottom-right corner

By default the panel docks to the bottom of the viewport at 400px height, with a vertical tab sidebar on the left.

## Panel Position & Size

A full-width bottom dock can cover bottom-anchored app UI -- a chat input, sticky footer, or bottom navigation. The panel is dockable and resizable so it can stay open next to that UI instead of on top of it:

- **Dock position**: The three dock buttons in the panel header switch between **bottom** (default, full width), **left**, and **right** (full height side panels). Docking to a side keeps the bottom of your page visible and interactive -- useful when developing chat-style views.
- **Resize**: Drag the panel's inner edge (top edge for the bottom dock, the page-facing edge for side docks) to resize it. Size is clamped to sane bounds (min 160px height / 320px width, max 90% of the viewport).
- **Persistence**: Dock position and size persist per view via `localStorage`, alongside the existing open/active-tab state.

The floating toggle button automatically moves out from under the open panel and returns to the bottom-right corner when the panel closes.

You can also change the dock programmatically. The panel is created automatically as `window.djustDebugPanel`, so use its `setDock()` method:

```javascript
window.djustDebugPanel.setDock('right');  // 'bottom' | 'left' | 'right'
```

Don't construct a second `new DjustDebugPanel(...)` on a page where the panel was already auto-initialized: that adds a duplicate toggle button, panel and keyboard handler. A per-view dock saved in `localStorage` also overrides any initial dock.

## Event Handlers Tab

Lists all event handlers registered in the current LiveView, including:

- **Handler name** (e.g., `search`, `filter_by_status`)
- **Description** from docstrings or `@event_handler(description=...)`
- **Parameters** with name, type, required/optional, and defaults
- **Decorators** applied (e.g., `@debounce`, `@cache`)

```
search
  Search properties with debouncing

  Parameters:
    value: str = ""
    **kwargs

  Decorators: @debounce
```

Use this tab to discover available events, verify parameter names for templates, and confirm decorators are applied.

## Event History Tab

Real-time log of every event triggered during your session:

- **Event name** and **timestamp**
- **Duration** in milliseconds
- **Parameters** as expandable JSON
- **Status** -- green for success, red for errors

```
search | 45.2ms | 4:32:15 PM   [Click to expand]

  Parameters:
  {
    "value": "luxury apartment",
    "_skipDecorators": false
  }
```

### Key Features

- **Circular buffer**: Retains the last 100 events (configurable via `window.djustDebugPanel.config.maxHistory`)
- **Filter by name**: Substring search to find specific events
- **Filter by status**: Show all, errors only, or successes only
- **Copy JSON**: Copy event data for use in unit tests
- **Export all**: Download entire event history as JSON
- **Replay**: Re-trigger any event with its original parameters; inline status feedback (pending/success/error) auto-clears after 2 seconds

## VDOM Patches Tab

Visualizes Virtual DOM patch operations for debugging rendering and performance:

- **Patch count** and **timestamp** per update
- **Application time** (sub-millisecond precision)
- **Patch operations**: SetAttr, SetText, Replace, InsertChild, RemoveChild, MoveChild

```
3 patches | 0.85ms | 4:32:15 PM   [Click to expand]

  [
    {"type": "SetText", "path": [0,1,2], "text": "5 properties"},
    {"type": "SetAttr", "path": [0,3,0], "key": "value", "value": "luxury apartment"}
  ]

  Applied in 0.85ms
```

### Performance Targets

| Update type    | Patches | Time                |
| -------------- | ------- | ------------------- |
| Form input     | 1-2     | < 1 ms              |
| Typical update | 1-5     | < 2 ms              |
| List update    | 5-20    | < 5 ms              |
| Full refresh   | 50+     | Optimize if > 10 ms |

## Variables Tab

Shows current public instance variables and their values:

```
properties
  QuerySet
  <QuerySet [<Property: Luxury Apartment>, <Property: Beach House>]>

search_query
  str
  "luxury apartment"
```

Only public variables (not starting with `_`) are shown, following the JIT Serialization convention.

## Network Tab

Inspect WebSocket messages in real time:

- **Directional color coding**: Amber for sent messages, cyan for received
- **Expandable payloads**: Click any message to see full pretty-printed JSON
- **Copy to clipboard**: Copy raw JSON with visual feedback
- **Connection stats**: Messages sent/received, bytes transferred, reconnections, uptime

## Live Debug Updates

When `DEBUG=True`, every event response across WebSocket, SSE, and HTTP fallback includes a `_debug` payload with:

- Updated **variables** (view state after the event)
- **Handlers** metadata
- **Patches** applied
- **Performance** metrics (render time, diff time)
- **Turn timing** breakdown (`turn_timing`) for the live flamebar
- **Event name** that triggered the response

This keeps all debug tabs live after each interaction, not just from initial page load data.

## Turn Timings Flamebar

The **Timings** tab (and inline bars in the **Events** tab) streams per-turn phase timings under `DEBUG=True` across WebSocket, SSE, and HTTP fallback without requiring OpenTelemetry or `DJUST_CONFIG["tracing"] = True`. When both `DEBUG=False` and `DJUST_CONFIG["tracing"] = False`, turn-timing capture is skipped completely with zero runtime overhead.

Each turn row renders a stacked wall-clock phase flamebar (`handler`, `render`, `diff`, `send`), a nested database sub-track (`db_queries` and `db_ms`, which run inside `handler` and `render`), wire payload size (`patch_bytes` or full-HTML fallback bytes), and `retained_kb` (Rust VDOM + serialized public state).

Slow-turn highlights automatically flag common regressions with actionable fix hints:

- **N+1 query spike**: 3+ repeated `SELECT` shapes or 15+ queries in a single turn
- **Large state serialization**: serialized public state `>= 32 KB` or retained view memory `>= 256 KB`
- **Full-HTML fallback**: non-initial full-HTML replies with the exact reason (`no_patches`, `patch_compression`, `force_full_html`, `digest_miss`, `opaque_patch`, `size`, `static_render`)
- **Slow turn**: total turn duration `>= 100 ms`, naming the dominant phase

Filter turns by transport (`WebSocket`, `SSE`, `HTTP fallback`), toggle **Flagged only**, or expand any row to inspect the full phase and memory breakdown table.

## Common Workflows

### Debugging Parameter Mismatches

1. Trigger an event from the UI
2. Open **Event History** tab and expand the event
3. Compare sent parameters with expected parameters in **Event Handlers** tab

```
Event History shows:
  search { "query": "test" }        # Wrong parameter name

Event Handlers shows:
  search(value: str = "")           # Expects "value"
```

### Performance Optimization

1. Open **VDOM Patches** tab
2. Trigger an update
3. Check patch count and duration
4. If > 20 patches or > 5 ms, refactor the handler:

```python
# Before: 52 patches, 8.2ms
@event_handler
def filter_items(self, value: str = ""):
    self.filter_value = value
    self.items = self._get_filtered()
    self.count = len(self.items)
    self.message = f"{self.count} items"

# After: 3 patches, 1.1ms
@event_handler
def filter_items(self, value: str = ""):
    self.filter_value = value
    self._refresh_items()

def _refresh_items(self):
    self._items = self._get_filtered()

def get_context_data(self, **kwargs):
    context = super().get_context_data(**kwargs)
    context["items"] = self._items
    context['count'] = len(self._items)
    return context
```

### Creating Test Cases from Events

1. Interact with the app
2. Open **Event History** tab
3. Click **Copy JSON** on the event you want to test
4. Paste into your test file:

```python
def test_save_property(self):
    view = PropertyListView()
    view.mount(self.request)
    view.save_property(
        name="Luxury Apartment",
        address="123 Main St",
        price=500000.0,
    )
    assert Property.objects.filter(name="Luxury Apartment").exists()
```

## Troubleshooting

### Panel Not Appearing

1. Verify `DEBUG = True` in `settings.py`
1. Verify `debug_panel` is not `False` in `DJUST_CONFIG`
2. Refresh the page after enabling DEBUG
3. Check browser console for JavaScript errors
4. Verify `window.DJUST_DEBUG_INFO` exists in the console

### Event History Not Logging

1. Check browser console for errors
2. Verify events appear in the Network tab
3. Confirm `window.djustDebugPanel` is initialized

### Reducing Panel Overhead

```javascript
// Reduce history size (default: 100)
window.djustDebugPanel.config.maxHistory = 20;

// Or clear history manually via the "Clear" buttons
```

Close the panel when not actively debugging. Panel state (open/closed, active tab) is remembered per view class.
