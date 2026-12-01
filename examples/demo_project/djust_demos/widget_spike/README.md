# Widget adapter spike

This demo tests whether djust can host a JavaScript widget through its existing
hook and ignored DOM APIs. Open `/demos/widget-spike/` for React,
`/demos/widget-spike/vue/` for Vue, or `/demos/widget-spike/svelte/` for Svelte.
All three pages share the LiveView behavior and template.

## Run it

Use a working djust demo environment with its database migrated.

1. Run `npm ci` in this directory.
2. Run `npm run build` to build a separate bundle for each framework.
3. Start the demo project and open the widget spike route.
4. Type in both editors and click **Update left props**. Both drafts should stay.
5. Save the left draft. The left saved text and server save count should update.
6. Remove and restore the right editor. It should start with an empty draft.

From the repository root, run `npm test -- tests/js/widget_adapter_spike.test.js`
to exercise the shared hook with a plain JavaScript adapter.
`tests/playwright/test_widget_adapter_spike.py` exercises all three demos on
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
shallow ref for prop snapshots. Vue mounts in an inner container to keep its
`data-v-app` marker out of the wrapper's DOM shape checksum. The Svelte adapter
mounts once and passes new prop snapshots to the component through a writable
store. On teardown it unmounts with no outro and handles the returned promise.
All three expose the bridge through `useDjustWidget()`.

The spike uses client-side rendering and leaves SSR, streaming, prop diffs,
targeted server pushes, and production check and audit integration for later work.
