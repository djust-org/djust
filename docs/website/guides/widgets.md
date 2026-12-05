---
title: "Widgets"
slug: widgets
section: guides
level: intermediate
description: "Mount prebuilt client widgets and route actions through a LiveView"
---

# Widgets

Use a widget to mount a client-rendered component inside a Django LiveView.
djust renders the page and sends prop snapshots. The widget owns its mount's
contents and sends named actions to LiveView handlers.

## Use the notes editor

Pass a JSON object through the template context. The shipped notes editor
accepts `label`, initial `text`, and an optional `revision` to display. Its
`save` action sends `{"text": "..."}`.

```django
<main dj-root>
  {% load djust_widgets %}
  {% djust_widget "notes-editor" id="project-notes" props=notes_props on_save="save_notes" %}
</main>
```

Give each widget a stable ID that is unique on the page. For a widget in a
list, derive the ID from the record's stable key. Define `save_notes` as a
browser-callable `@event_handler` and validate and authorize the request
there. Keep sensitive data out of props. Each prop snapshot can use up to
64 KiB of JSON.

Run Django's `collectstatic` for deployment. The djust distribution includes
the editor's compiled assets. The application can serve them from its
configured static origin without Node or a frontend build. djust fetches a
widget asset when the widget first appears and uses the client script's CSP
nonce. Configured widget assets use the same origin as the djust client script.

## Register an adapter

Set `DJUST_WIDGETS` to a mapping from component names to relative Django
static paths. The built-in `notes-editor` name is reserved.

```python
DJUST_WIDGETS = {"sales-chart": "my_app/sales-chart.js"}
```

Have the built asset call `window.djust.widgets.register(name, adapter)`
with the same name. The adapter implements this synchronous contract:

```javascript
window.djust.widgets.register("sales-chart", {
    mount(element, props, { emit }) {
        // Render inside element. Call emit("select", {id}) when the user acts.
        return {
            update(nextProps) { /* Apply the new JSON snapshot. */ },
            destroy() { /* Dispose of the renderer and its listeners. */ },
        };
    },
});
```

- djust owns the keyed wrapper and its attributes. The adapter owns the
  contents of the ignored mount. Put any renderer-owned attributes on a child
  inside that mount.
- A surviving mount receives changed props through `update()` and keeps its
  local state. Removing the mount calls `destroy()` and disables its bridge.
- `emit(action, payload)` resolves to the [normal hook event outcome](hooks.md#event-outcomes).
  The template maps permitted actions to server handlers using `on_<action>`.
- Ship an already built asset to support a Django-only deployment. The
  application's own asset build can compile custom components.

## Check and audit

Run `python manage.py check --tag djust` for [T032](error-codes.md#t032-invalid-widget-declaration-or-asset-registration).
Run `python manage.py djust_audit --json` to see each widget's source location,
identity, static asset, and action mapping. Computed names, IDs or handler
names are reported as unresolved. The audit omits props and payloads.

The [plain Django example](../../../examples/widget_demo/) includes an
interactive HTML tutorial at `/tutorial/`. Reroute a support ticket while
drafting a handoff note, then see how Django and the editor share the work.
