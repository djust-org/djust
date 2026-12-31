# Playwright Browser Automation Tests

Manual browser automation tests using Playwright. These tests require a running development server and are not part of the automated CI test suite.

## Prerequisites

```bash
# Install Playwright
pip install playwright
playwright install chromium
```

## Running Tests

```bash
# Start development server in one terminal
make start

# Run tests in another terminal
python tests/playwright/test_loading_attribute.py
python tests/playwright/test_cache_decorator.py
python tests/playwright/test_draft_mode.py
```

## Available Tests

- **test_component_interactions_2985.py** - #2985 SortableList, SortableGrid, JsonViewer and LogViewer hooks in headless Chromium against a real LiveView over WebSocket: mouse and keyboard reorder, server re-render agreement, expand/collapse and copy, streamed and re-rendered log following, and an app's own hook of the same name keeping its place; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_component_batch3_2985.py** - #2985 batch 3 ActivityFeed, Terminal and Tour hooks in headless Chromium against a real LiveView over WebSocket: pushed events and lines, ANSI parity between server-rendered and streamed lines (computed style), following a 2,000-line stream, pathological escape sequences, tour spotlight/ring/popover placement (also in a transformed ancestor), missing and far targets, keyboard and focus, and an app's own hook of the same name keeping its place; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_component_batch5_signature_2985.py** - #2985 batch 5 SignaturePad hook in headless Chromium against a real LiveView over WebSocket, with the server validating every value through `decode_signature_data_url`: mouse, CDP touch (the page does not scroll) and pen-pressure drawing, ink where the pointer was at device pixel ratios 1/2/3, in RTL and on a 320 px container, Clear/Undo/empty state, the saved PNG at the pad's own size, the 2 KB and 12 KB caps, the default 64 KiB frame limit ("Message too large" then a smaller resend), the keyboard-only typed-name path, forged values (bomb header, zlib bomb, bad CRC, trailing data...), a patch mid-stroke, the server disabling the pad, five toggles without double-binding, hostile label/name, and an app's own hook keeping its place; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_component_batch5_cropper_2985.py** - #2985 batch 5 ImageCropper hook in headless Chromium against a real LiveView over WebSocket, with the server cropping through `djust.components.cropping.crop_image` (needs Pillow in the server's interpreter): the box in natural pixels (800, 1600 and 6000 px images, a 150 px one smaller than its minimum), mouse/CDP-touch/keyboard moving, resizing and drawing, a locked 16:9 and 1:1, the right pixels cropped (four-quadrant image), an EXIF-rotated JPEG cropped upright where a raw-pixel crop gets another region, window resizes, a swapped image, a patch mid-drag, five toggles, forged boxes and a gigapixel-header image refused, a broken image, RTL, hostile alt text and an app's own hook; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_combobox_escape_blur.py** - the combobox inside a `{% modal native=True %}` and a sheet, each with an app-level `dj-window-keydown.escape` binding: with the list open, Escape closes only the list (the dialog stays open, the binding and the server see nothing) and a second Escape closes the dialog; a typed exact label followed by one Tab commits the option to the server, moves focus to the next control and leaves the list unfiltered; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`)
- **test_hook_lifecycle_3656.py** - #3656 `dj-hook` lifecycle contract in headless Chromium against a real LiveView over WebSocket: each hook mounted once on load, a keyed reorder keeps every instance and node (at most one `updated()` each, only for the moved items since #4001; no destroy/mount), a tag change gives `destroyed()` before the new node's `mounted()`, a hook nested in an inserted hook is mounted parent first with no `updated()` in that update, a hook in a `dj-update="ignore"` region keeps its instance, a hook whose `beforeUpdate()`/`updated()` throw does not stop the patch or the other hooks (untouched hooks get no `updated()`), and a dropped socket gives each hook one `disconnected()` then one `reconnected()`; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`)
- **test_widget_contract_4322.py** - #4322 widget contract in headless Chromium with the shipped Chart.js adapter and an in-repo contenteditable editor fixture (test-only; Chart.js comes from the `chart.js` devDependency): several instances of one widget, a keyed move across parents, removal while an async `mounted()` is pending, full recovery after a failed patch (`html_recovery`), `dj-navigate` / `live_redirect` and Back, IME composition and caret across a patch and a morph, reconnect with server state restored, every `pushEvent(..., {outcome: true})` status, over WebSocket, SSE and HTTP-only, and a nonce-only CSP page with the adapter and a `{% colocated_hook %}`; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`; needs `npm ci`)
- **test_mcp_app.py** - a LiveView served as an MCP App (`djust.mcp.apps`) in headless Chromium, with the script as the chat client: the specification's sandbox proxy on another origin, its default Content-Security-Policy and an opaque-origin inner iframe. Mount with the tool's arguments, clicks, a form, `dj-model`, background work, the host's theme, size and links, no network request or policy violation, a lost tool call, and teardown; with `MCP_APP_SERVERS=2` two server processes take the calls in turn and one is killed (`MCP_APP_REDIS` for the channel layer they share); self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`, `SHOTS_DIR`, and `MCP_APP_HOST_JS` to swap in another host)
- **test_keyboard_nav_escape.py** - Escape inside a `role="dialog"` only ever uses an explicit close control (`.dj-modal__close` or `data-dj-close`): a Delete control that comes first is not pressed, a dialog with no close control sends nothing, the stock modal still closes once and its Tab trap still wraps, and a component that handles Escape/Tab itself reaches the server exactly once with its value; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`)
- **test_page_shell_fallback_3036.py** - #3036 page-shell fallback in headless Chromium, self-contained (builds and serves its own three-page project; `DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`): a destination with a different shell is a real load, including with a `#fragment` and on Back onto a hashed entry
- **test_body_root_3302.py** - #3302 `<body>` as a root in headless Chromium against a real LiveView over WebSocket, SSE and HTTP-only, self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`, `BODY_ROOT_ONLY` for a subset, `BODY_ROOT_EXTRA_PYTHONPATH` to run another djust build, e.g. the version before the change): three top-level siblings with a conditional one, focus, input value and scroll kept, extension-style nodes and scripts left alone, `{% extends %}` bases, embedded and sticky children, `dj-navigate` and Back, lazy views, reconnect, an app-toggled body class, `dj-click` on `<body>`, the wrapper and `dj-view`-on-body-with-inner-`dj-root` layouts as controls, and `dj-view` / `dj-root` on `<html>` or `<head>` (ignored: nothing mounts, the page stays intact, one console warning)
- **test_insert_subtree_namespace.py** - an `{% if %}` / `{% elif %}` block inserted inside `<svg>`, `<math>`, an SVG or MathML root, `foreignObject`, HTML `annotation-xml` or a plain `<div>`, rendered by the real Rust renderer and applied with the real `client.js` in headless Chromium: the patched page has the same elements (namespace, name, attributes, text) and the same load, error and navigation events as a full render; self-contained, no server (`DJUST_PYTHON` imports `djust._rust`, optional `CHROMIUM_EXECUTABLE`)
- **test_move_before.py** - a keyed reorder applied with the real `client.js` in headless Chromium 133 or later: the moved item's iframe does not load again, and its focus, selection and scroll position stay; without `moveBefore()` the order is still right; self-contained, no server (optional `CHROMIUM_EXECUTABLE`)
- **test_loading_attribute.py** - Tests @loading HTML attributes (disable, class, show, hide)
- **test_a11y_rendered_3700.py** - #3700 `djust_audit --a11y --url` in headless Chromium with the real axe-core: a page with low-contrast text and no landmark gets a serious `color-contrast` violation naming the node (and `region`), fails `--strict` and passes normal mode; a clean page passes `--strict`; a 404 is reported as not audited; the same exit codes end to end through `manage.py djust_audit`; self-contained, serves its own static pages (needs `pip install 'djust[a11y]'`, optional `DJUST_SERVER_PYTHON`)
- **test_component_batch5_image_upload_2985.py** - #2985 batch 5 ImageUploadPreview hook on djust's own upload pipeline in headless Chromium against a real LiveView (`UploadMixin`) over WebSocket: thumbnails at once from object URLs, bytes and event count at the server, type/size/count pre-checks (the server's registration count proves a refused file was never sent), a server-refused SVG marked, Cancel of a 40 MB upload in flight, single-image replace, drag and drop, a plain input with no slot, object URLs given back on remove/replace/teardown/toggle, the server's previews taking over, keyboard and focus ring, announcements, RTL at 320 px, hostile file names, `img-src` with and without `blob:`, and an app's own hook keeping its place; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_interactive_acceptance.py** - ADR-034 C4 acceptance: async and failing callbacks, `close`, duplicate/stale observations, keyboard focus, legacy plain `DropdownMenu`, two-browser isolation (`ACCEPTANCE_BASE`, default `http://localhost:18438`; standalone)
- **test_interactive_collection.py** - ADR-034 keyed `DropdownMenu.collection()`: independent rows, reorder, removal from the member's own callback, stale identities refused, re-add, keyed observations (`COLLECTION_BASE`, default `http://localhost:18438`; standalone)
- **test_interactive_dropdown.py** - ADR-034 interactive `DropdownMenu`: two same-type server menus, forged selections, client-owned popover observations (click/Escape/outside/keyboard), no-op observers, reconnect reporting (`DROPDOWN_BASE`, default `http://localhost:18438`; standalone)
- **test_model_form.py** - ADR-035 managed edit object (`ModelFormMixin`) over WebSocket, SSE and HTTP-only: render, field error, save, Back navigation, forged identity, identical denials (`MODEL_FORM_BASE`, default `http://localhost:18437`; standalone, exits non-zero on failure)
- **test_strict_parameters.py** - ADR-036 strict event parameters over WebSocket, SSE and HTTP-only (`STRICT_BASE`, default `http://localhost:18436`; standalone, exits non-zero on failure)
- **test_component_batch4_2985.py** - #2985 batch 4 DashboardGrid, MentionsInput, CursorsOverlay and CollabSelection hooks in headless Chromium against a real LiveView over WebSocket: pointer, touch and keyboard moves and resizes sent as `{id, col, row}` / `{id, width, height}` (also right-to-left and scaled, a patch shifting the panels mid-drag, an event the server ignores, forged payloads against the documented handlers), the @-mention combobox and its `{text, mentions}` submit, cursor labels kept inside and apart (also after a resize, with reduced motion), CSS-highlight anchoring of a target's text (scrolling, edits, transformed ancestors, hostile colours, teardown), and an app's own hook of the same name keeping its place; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)
- **test_multi_view.py** - #3252: the page view, two lazy views hydrated by one `mount_batch` and a click-hydrated view on one WebSocket answer their own clicks and pushes, and mount again after a reconnect (`MULTI_VIEW_BASE`, default `http://localhost:18439`; standalone, exits non-zero on failure)
- **test_multi_view_sse_http.py** - #3252 over SSE and with no live transport: the page view and the lazy views answer their own clicks over an SSE stream (a `dj-hook` pushes to its own view, the views mount again after the stream is re-established), and with no `EventSource` lazy hydration is reported `view_unavailable` while the page view keeps answering over HTTP (`MULTI_VIEW_BASE`, default `http://localhost:18439`, same demo page as `test_multi_view.py`; optional `CHROMIUM_EXECUTABLE`; standalone, exits non-zero on failure)
- **test_component_optional_events_2985.py** - #2985 ResizablePanel `resize_event` and FileTree `toggle_event` in headless Chromium against a real LiveView over WebSocket: a drag sends `{size}` once when it ends and keyboard notifications coalesce after a 250 ms quiet period and the server's clamped value is what shows, folder clicks and keys send `{path, expanded}` once per change (nested paths, no event for focus moves, file selection or a server re-render), components without the kwarg send nothing, forged payloads are rejected by the documented handlers; self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE`)
- **test_embedded_directives.py** - ADR-037 row 20 / #3104: `dj-shortcut`, `dj-click-away`, `dj-paste` and `dj-click` inside an embedded `{% live_render %}` child reach the child over WebSocket, SSE and HTTP-only (`EMBEDDED_BASE`, default `http://localhost:18438`; standalone)
- **test_cache_decorator.py** - Tests that a repeated `@cache` call shows its own result without running the handler
- **test_draft_mode.py** - Tests DraftModeMixin functionality
- **test_component_batch5_map_picker_2985.py** - #2985 batch 5 MapPicker hook and its vendored Leaflet in headless Chromium against a real LiveView over WebSocket: Leaflet loaded once and lazily with Subresource Integrity, click/tap/keyboard picking (marker under the pointer, also RTL), validated numbers reaching the server, server position/zoom/unrelated patches/a patch during a drag, resize, toggling the map five times without double-binding, unreachable and offline tiles, no tile request for `tile_url=""`, default OpenStreetMap tiles and attribution, a tampered Leaflet refused, a strict Content-Security-Policy, hostile attribution/label as text, an app's own hook keeping its place, and the same under `ManifestStaticFilesStorage` (hashed names, rewritten stylesheet images); self-contained (`DJUST_SERVER_PYTHON`, optional `CHROMIUM_EXECUTABLE` and `SHOTS_DIR`)

## Notes

- Scripts that claim SSE or HTTP-only runs use `_transports.py`. The page's own
  configuration script re-assigns `window.DJUST_USE_WEBSOCKET` after a plain init
  script, so the setting must be pinned. `TransportWatch` then fails the run if the
  page used another transport.

- These are **manual tests** for debugging and verification
- They run against http://localhost:8002 (default dev server)
- They use headless browsers by default, change `headless=False` to see the browser
- These tests are **not** included in `make test` - they're for manual verification only

## Why Separate from CI?

These Playwright tests:
1. Require a running development server
2. Are slower than unit/E2E tests
3. Are primarily for manual debugging and verification
4. Would add complexity to CI setup

For automated testing, see:
- `tests/e2e/` - E2E pytest tests (included in CI)
- `tests/unit/` - Unit tests (included in CI)
- `tests/js/` - JavaScript tests (included in CI)

- `test_component_batch5_voice_2985.py`: VoiceInput browser UI and real LiveView/WebSocket transcript delivery. Simulates SpeechRecognition callbacks; does not open a microphone or validate vendor recognition services. Covers final/interim delivery, focus/teardown aborts, permission feedback, unsupported API, escaped transcripts and custom hooks.
