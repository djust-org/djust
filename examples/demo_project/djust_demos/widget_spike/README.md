# Widget adapter spike

This demo tests whether djust can host a JavaScript widget through its existing
hook and ignored DOM APIs. Open `/demos/widget-spike/` for React or
`/demos/widget-spike/vue/` for Vue. Both pages use the same LiveView and template.

## Run it

Use a working djust demo environment with its database migrated.

1. Run `npm ci` in this directory.
2. Run `npm run build` to build separate React and Vue bundles.
3. Start the demo project and open the widget spike route.
4. Type in both editors and click **Update left props**. Both drafts should stay.
5. Save the left draft. The left saved text and server save count should update.
6. Remove and restore the right editor. It should start with an empty draft.

`npm test` exercises the shared hook with a plain JavaScript adapter.
`tests/playwright/test_widget_adapter_spike.py` exercises both demos on
WebSocket and HTTP. The WebSocket cases also request full HTML recovery.
Set `DJUST_BASE_URL` to your demo server URL if it uses a different port.

## Renderer contract

```js
// One registry entry per component name.
const adapter = {
    mount(element, props, { emit }) {
        // Render into element and use emit(action, payload) for declared actions.
        return {
            update(nextProps) { /* Apply a new JSON prop snapshot. */ },
            destroy() { /* Dispose of the widget. */ },
        };
    },
};
```

djust owns the outer wrapper and its hook values. The renderer owns the
ID-bearing `dj-update="ignore"` child. The hook updates a surviving renderer
only when its prop snapshot changes. Removing the widget ends its lifecycle.

The template declares which actions map to which LiveView handlers.
`emit()` uses the existing hook event path. LiveView handlers still validate
and authorize requests. Widget props are visible to the browser.

The React adapter uses `createRoot`. The Vue adapter uses `createApp` and a
shallow ref for prop snapshots. Both expose the bridge through
`useDjustWidget()` and share the same hook and template tag. The Vue adapter
creates an inner container to keep Vue's `data-v-app` marker inside the
ignored subtree. djust includes the wrapper's own attributes in its DOM
shape checksum. The spike
uses client-side rendering and leaves SSR, streaming, prop diffs, targeted
server pushes, and production check and audit integration for later work.
