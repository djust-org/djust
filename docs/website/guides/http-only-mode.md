---
title: "HTTP-Only Mode"
slug: http-only-mode
section: guides
order: 25
level: intermediate
description: "Run djust without WebSockets: HTTP polling for environments where WS is blocked."
---

# HTTP-Only Mode (Without WebSocket)

> **Adopting djust incrementally?** See the [Progressive Adoption Guide](progressive-adoption.md) for the full Gunicorn + patched HTTP → SSE → WebSockets + Redis + `db_worker` ladder and `djust new --template minimal-wsgi`.

djust can run without WebSockets, in two ways that suit different deployments.

| | Stateless page POST | SSE transport |
|---|---|---|
| What it is | each event is one `POST` to the page's own URL; the answer updates the page | an `EventSource` stream from the server, plus one `POST` per event |
| Server state | none between requests: each POST builds the view again and restores the fields declared `persist="server"` | the view object lives in the process that holds the stream |
| Several processes or nodes | any process can answer any request; no sticky routing | the stream and its event POSTs must reach **the same process**: an event POST that lands on another one is answered 404 and the event is dropped. Needs sticky routing, or one worker |
| Server push (`tick_every`, `self.server_push()`), loading states from `start_async` | no: there is no channel from the server. Use [`dj-poll`](#polling-instead-of-server-push) | yes |
| Infrastructure | plain HTTP | a streaming response the proxy does not buffer, and an open connection per client |
| Answers | patches when the page is reproducible, the whole page otherwise ([below](#patches-over-the-page-post)) | patches |

**The stateless page POST is the HTTP-only mode that scales across processes.** It is also what every page falls back to whenever an event cannot go over a socket or a stream: before the WebSocket has mounted the view, while it reconnects, when its mount was rejected, in a browser without `EventSource`. So every djust page uses it at some point, with no configuration.

**SSE is the option for a deployment with sticky routing** (or a single process) that wants server push without WebSockets.

With `use_websocket: False`, the client opens the SSE stream when the browser has `EventSource`, and uses the page POST when it does not.

## Configuration

### Option 1: Django Settings (Global)

Add to your `settings.py`:

```python
DJUST_CONFIG = {
    'use_websocket': False,  # Disable WebSocket, use HTTP-only mode
}
```

### Option 2: Programmatic Configuration

```python
from djust.config import config

# Disable WebSocket
config.set('use_websocket', False)
```

### Mount the SSE endpoint

The SSE transport needs its URL patterns. A project made with `djust new` routes them already; in any other project, add them to your root URLconf:

```python
from django.urls import include, path
from djust.sse import sse_urlpatterns

urlpatterns = [
    # ...
    path("djust/", include(sse_urlpatterns)),
]
```

Without these routes the stream at `/djust/sse/<session>/` returns 404, the client marks the transport disabled and fires `dj-disconnected`, and events do nothing.

## How It Works

### With WebSocket (Default)

```
Browser                    Server
   |---WebSocket Connect--->|
   |<--Connected------------|
   |---Event: click-------->|
   |<--Patches--------------|
   |---Event: change------->|
   |<--Patches--------------|
```

### With `use_websocket: False` (SSE transport)

```
Browser                                   Server
   |---GET /djust/sse/<session>/ (EventSource)-->|
   |<==stream: patches ==========================|
   |---POST /djust/sse/<session>/message/ ------>| (event + params)
   |<==stream: patches ==========================|
```

### The stateless page POST

```
Browser                               Server
   |---GET <page URL> ------------------>|  the page, with a digest of its render
   |---POST <page URL> ----------------->|  event + params + the digest
   |<--JSON: patches + the next digest---|  (or the whole page: see below)
```

### Patches over the page POST

A page POST has no earlier render to diff against, because the view is built again for each request. djust renders the restored view once **before** the handler, runs the handler, renders again and answers with the difference: about a hundred bytes instead of the page, and the browser's own state (text typed into other inputs, an opened `<details>`, classes a script set) is left alone, as it is over a socket.

That is only correct if the render before the handler is the page the browser is showing, node for node. The server checks both halves of that without storing anything. The page and every answer carry a token in two parts:

- a **digest** of the render they deliver, keyed from `SECRET_KEY` and bound to the session, the signed-in user, the path and the view. The client sends the latest one back; it matches only if a fresh render of the saved state reproduces what the client was last sent.
- the **shape** of that render: a checksum of its tree, every element with its attributes and every text, in document order. The client computes the shape of its own DOM and sends that. Patches are addressed by position, so a DOM that a script, a hook or a still-playing `dj-remove` exit has changed would take them on the wrong node. While its DOM has another shape the client sends no token at all, and it checks the shape again at the moment it applies an answer. The client's shape is compared with the server's own, so it does not matter when the DOM was changed: rows a script reordered before djust started, or in a callback after a patch, give another shape. (Attributes client code normally writes on a server-rendered page are left out: `class`, `style`, `aria-*`, `hidden`, `open`, `disabled`, `checked`, `selected`, `tabindex`, `role`, the `dj-id`, `data-djust-*`, `data-dj-*`, `data-upload-*`, `data-stream-*` and `data-live-hydrated` markers, `data-theme` and `data-theme-mode`, and four names djust's own widgets write in the browser: `data-open` (popovers), `data-current` (the theme toggle), `data-position` and `data-visible` (the tutorial bubble). These names are left out even when your template renders them, for example a sortable list that puts `data-position` on each row: two rows that differ only in these attributes count as equal, so a script that swaps them is not noticed. Give such rows a `data-key` or an `id`, which are counted.)

- **Both match:** the answer is the patches.
- **Anything else:** the answer is the whole page, exactly as before this existed. That covers a first request with no token, a second tab that changed the state the tabs share, a template changed by a deploy between two requests, a page that renders differently each time, and a page whose DOM something else has rearranged.

Nothing in the token is secret or trusted. The patches are always computed from the server's own two renders, so a forged or replayed token can only select the whole page.

The render before the handler runs on a **copy** of the view, which is then thrown away; only its compiled template and rendered tree are kept. So nothing it evaluates (a queryset's rows, a `cached_property`, a paginator's count) is there when the handler's render runs: a row the handler changed in the database is in the answer, as it is in a whole-page answer.

If a patch answer cannot be applied after all (the DOM changed while the request was out), the client asks for the page again with a POST that carries no event (`X-Djust-Resync: 1`). The server restores the saved state, runs every check an event passes and no handler, and answers with the whole page. Nothing is lost: unlike a reload, which is a new page load and mounts the view again.

**What makes a page reproducible.** The pre-handler render must equal what the browser shows, so everything the last answer showed has to come back on the next request:

- State an event changes must come back on the next request. The view's public attributes, `FormMixin` input and errors included, are saved server-side for the page's tab ([what survives](state-survival.md)); a value that cannot be saved is back at its `mount()` value on the next request, so the next answer is the whole page (which is also the correct page). Secret form input (a password, a one-time code) is never stored.
- Output that differs on every render (a clock, a random id) never matches. After two whole-page answers in a row the client stops sending the token for a while, so such a page costs one render per event, as before.
- DOM that client code adds, removes, reorders or rewrites inside the root (a widget library, a hook's `mounted()`, a script that changes a text or a `data-*` attribute) changes the page's shape, so that page is answered with whole pages. Put such DOM under `dj-update="ignore"`, or outside the root.
- A page whose markup the browser parses into another tree than it spells out (a `<table>` with no `<tbody>`, a `<div>` inside a `<p>`) never has the server's shape and is answered with whole pages.

**What is never patched** (the answer is the whole page, with no extra render): a view with `temporary_assigns` or streams, a page whose template embeds another view (`{% live_render %}`, `dj-lazy`), an event addressed to a component or an embedded child, and an `@cache` request. A page whose render contains a `dj-update="append"`, `"prepend"` or `"replace"` container or a virtual list (`dj-virtual`) is answered with the whole page too. A `dj-update="ignore"` region, such as the `{% dj_flash %}` container, does not turn patches off (#4283): its children are the client's, so neither side counts them in the shape, and only an answer whose patches would address the region itself is the whole page. The attributes are read from the render's tags, so `dj-update` written in the page's text (a code sample) changes nothing.

**The cost** is the second render. An event answered with patches takes up to about twice the server time of the same event answered with the whole page: we measured between 1.2 and 2.2 times on tables of 1,000 rows (70 → 86 ms on one page, 63 → 140 ms on another). `get_context_data()` and the context processors run twice (once on the copy, once on the view), and so does everything they do: their queries, and any side effect such as an audit log entry, a counter or a write. Copying the view and computing the shape are a small part of it (well under a millisecond on a small page, a few milliseconds on a page of a thousand rows). A view that cannot be copied (it holds a lock, an open file, a connection) is answered with the whole page.

**When to turn it off.** Keep the whole-page answer and the single render for a view when:

- `get_context_data()` or a context processor has a side effect that must happen once per event;
- the render is expensive enough that doubling it matters more than the smaller answer;
- client scripts or widgets restructure the DOM inside the root. Nothing breaks (the client then sends no token and gets whole pages), but nothing is gained either; put such DOM under `dj-update="ignore"` or outside the root if you want patches.

```python
from djust import LiveView
from djust.decorators import state


class ReportView(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root>{{ total }}</div>"
    http_fallback_patches = False  # whole-page answers, one render per event
    total = state(0)
```

or for every view:

<!-- doc-snippet-check: skip -->
```python
DJUST_CONFIG = {
    "http_fallback_patches": False,  # default True
}
```

**Compression.** A whole-page answer is the root's HTML as JSON, and many deployments do not compress `application/json` (nginx's default `gzip_types` is `text/html` only). djust therefore gzips a page-POST answer of 200 bytes or more itself, for a client that accepts gzip, using Django's `GZipMiddleware` rules (including its padding against BREACH). A 100-row table goes from about 29 KB to about 4 KB. A response that is already encoded is left alone, and a `GZipMiddleware` of your own does not compress it twice. `DJUST_CONFIG["http_fallback_compress"] = False` leaves compression to your proxy. An answer carries the page's parameter-contract manifest only when the browser does not already hold it; otherwise it names the one it holds, so a small patch answer stays small.

### Polling instead of server push

The page POST has no channel from the server to the browser: `tick_every`, `self.server_push()`, `push_to_view`, presence and the loading state of `start_async` need a WebSocket (or, except presence, the SSE stream). What works on every transport is `dj-poll`: a timer in the browser that sends an ordinary event (every 5 seconds by default, paused while the tab is hidden).

### What the page-POST fallback keeps between events

Every POST to the page URL builds a fresh view instance and gets back the state the previous request saved.

**How a POST builds the view.** As in 1.x, the view is rebuilt from the state the previous request saved (its public attributes, the `_private` attributes `mount()` created, its `state()` fields), and `mount()` does not run again; then `handle_params()` reads the URL and `handle_restore()` runs. `mount()` runs only when nothing is saved yet, or when something of the view could not be saved (a queryset, the request's user, a component, work `mount()` queued): then `mount()` re-creates it and the saved state is put back over it. Read what must be current on every request in `handle_restore()` or `get_context_data()`. The URL is read after the state is restored, as on the socket, so a value `handle_params()` derives from the URL takes the URL's value on every POST. Saving is server-side only; what reaches the template is still decided by [explicit exposure](../state/explicit-exposure.md).

An interactive component (`DropdownMenu`) works over the fallback: its id is derived from its declaration and its state is saved with the view's declared state (see [Interactive Components](interactive-components.md#persistence-keyboard-and-security)). A view still on the 1.x exposure policy keeps none of this between requests; see [Migrating to djust 2.0](migrating-to-2.0.md#state-a-legacy-view-no-longer-keeps).

Whenever the fallback runs `mount()` it then runs `handle_params(params, uri)`, as the GET and the socket mount do, with the POST's own query string (the browser posts to `window.location.href`, so `?scope=mine` is on the request). A page that reads its URL there meets the event with the state the browser shows, and the answer is computed against that page, not against `mount()`'s defaults.

`start_async()` and `@background` work runs inside the request, before the answer is rendered, because the fallback has one response and no later frame to deliver a result. The handler's loading state is therefore never rendered on this transport: the one answer holds the result.

- **What runs.** Work the handler queued, always. Work `mount()` or `handle_params()` queued (a page that loads its rows after its first render, `assign_async`) runs right before the handler, after every refusal (object permission, handler permission, `@rate_limit`, parameter validation), so a refused request starts none of it. Since `mount()` runs on every POST, so does that work: a slow loader is started again by each POST, and a side effect of `mount()` that must happen once per page load (a counter, a one-time token) belongs outside a page used over the fallback.
- **How it runs.** Each task goes through the same dispatch the socket uses, so `async def` callbacks, `cancel_async()` and `handle_async_result(name, result=..., error=...)` behave as they do there; a failing task is logged and handed to `handle_async_result` rather than failing the request. Tasks run **one after another, in the order they were queued**, so the request's latency is the sum of the tasks (three loaders of half a second each take about a second and a half), where the socket runs them concurrently. Work that queues more work runs in further rounds, up to eight, and anything still queued after that is dropped with a warning.
- **Deadline: `http_fallback_background_timeout`.** By default nothing bounds a task: one that does not return holds the POST open for as long as it runs, and a sync callback runs on the request thread. Set a deadline, in seconds, to bound the POST:

  <!-- Normal markdown: the fence sits inside a list item, so it is
       indented, and the checker does not dedent before parsing. -->
  <!-- doc-snippet-check: skip -->
  ```python
  DJUST_CONFIG = {
      "http_fallback_background_timeout": 30,  # default None: no deadline
  }
  ```

  (`DJUST_CONFIG` is read too. A value that is not a number from above 0 up to `threading.TIMEOUT_MAX` (about 9.2e9 seconds, the longest a thread can wait; a larger one is rejected, not clamped) means no deadline, and system check [C028](error-codes.md#c028-invalid-http_fallback_background_timeout) reports it. It applies to the page-POST fallback only; the socket and SSE transports run their tasks concurrently and are not held by one.)

  - **Per request, not per task.** It is the total time one POST waits for background work: one budget shared by mount's work, the handler's work and a page's work after a child's event. Per-task deadlines would let N tasks hold the request for N times as long. The clock starts when the first task does, so a slow handler does not spend it.
  - **Why tasks run on a worker thread.** A sync callback goes through `async_to_sync`, which runs it on the request thread, so nothing that waits on it from outside could ever free the request. With the key set, each task runs on a daemon worker thread (in a copy of the request's context, closing the database connections it opened when it ends) and the request waits on it only while the budget lasts. The cost: the callback no longer shares the request's database connection, so under `ATOMIC_REQUESTS` it does not see the handler's uncommitted writes. That is why the key is off by default.
  - **Async callbacks run on a private event loop.** An `async def` callback under a deadline runs on its own event loop in the worker thread, not the server's. Without the key, under ASGI, `async_to_sync` hands it back to the loop the view runs on. So an object bound to the server's loop and created elsewhere (an async redis or `httpx` client built at import, the channel layer) is on the wrong loop in the callback and fails there, but only when the key is on. Create such clients inside the callback, or keep the work on the socket or SSE transport.
  - **Abandoned threads are capped.** Each abandoned sync callback is a live thread holding a database connection until it returns, and any worker in flight can become one. So worker slots are reserved atomically before a worker starts: at most 16 workers, abandoned ones that have not ended plus ones a POST is still waiting for, may exist in the process at once (`_HTTP_BACKGROUND_MAX_ABANDONED` in `djust/mixins/request.py`; a constant, not a setting). Concurrent POSTs cannot overshoot it, which also means at most 16 background tasks run on workers at once per process under a deadline. Past it a new task is not started: a warning is logged and `handle_async_result` gets a `TimeoutError` ("not started: ... background worker threads (abandoned or still running) hold the 16 slots"). A slot is released when its worker finishes, or when an abandoned one ends. A callback that hangs on every POST therefore costs 16 threads and then fails fast, instead of piling up without limit.
  - **At the deadline** the fallback stops waiting and answers from the state at that moment: the running task is abandoned and every task still queued (this round's and any a timeout handler queues) is dropped without starting. A warning names them. `handle_async_result(name, result=None, error=...)` is called for each with a `TimeoutError`, whose message says whether the task "did not finish" or was "not started", so the view can clear a spinner or show a message.
  - **What happens to the abandoned task.** An `async def` callback is cancelled: it gets `CancelledError` at its next `await` and its `finally` blocks run. A sync callback cannot be cancelled (Python cannot stop a thread): it **keeps running** to its end, and its result or exception is discarded, never delivered to `handle_async_result`. It can still write to the view object the answer was rendered from. That object is discarded after the response, so a write that lands after the render is in neither the answer nor the state saved for the next request, but one that lands during the render can race it; anything it did outside the view (database writes, files, other services) is not undone. An `async def` that blocks the event loop with a blocking call cannot be cancelled either, because cancellation needs the loop; the request still stops waiting.
  - **A deadline does not make a watcher safe.** It limits how long a POST waits, not how long the work runs: a watcher loop (`while not stop: sleep(...)`) or a subscription started in `mount()` would be abandoned, and left running on a thread, by every POST. Guard such work so it does not start on a fallback request (for example, `if not hasattr(self, "_websocket_session_id"): return` at its start, since only a live connection sets that attribute), or keep the view on the WebSocket or SSE transport.
- **An embedded child's event** answers with the child's own HTML. The page is mounted only to register its children, so the work its `mount()` queued is discarded, not run; the work the child's handler queued on the child or on its page does run.
- **An event the view does not define** starts none of the page's `mount()`-queued work (it passes no `@rate_limit` check).

A `live_redirect()` or `live_patch()` that a handler queues is returned as a `navigation` effect in the answer's `effects` list, as over the WebSocket ([Wire Protocol](../advanced/wire-protocol.md)), and the client applies it. After a `live_redirect()` nothing is rendered or saved for that request, so a handler can call `logout()` and then redirect. The flip side: a handler that changes state and then calls `live_redirect()` back to the same view's URL does not keep that change over the HTTP fallback, because the state is not saved. A `live_patch()` renders as usual and carries its effect beside the patches.

### What of the view is kept in the session

The view's state is kept in the Django session under djust's own keys (`_djust_auto_...` for the view's state, `_djust_explicit_...` for fields declared `persist="server"`, including the fields of an explicit embedded child). It is bound to the session, the user, the tenant and the route, expires after `DJUST_SERVER_STATE_MAX_AGE` (one hour), and needs a server-side session engine; with signed-cookie sessions nothing is saved. The 1.x `liveview_<path>` keys are never read. The 1.x setting that switched this off, `DJUST_CONFIG["view_state_in_session"] = False`, is refused at startup: delete it.

What is not saved: a `state(..., persist=False)` field, names on the sensitive-field list, and values that cannot be saved (which make the next request run `mount()` again). Saved state past 512 KB per view is refused whole, never saved in part.

So a form must post what identifies its target. Nothing of the page's open UI state survives between POSTs: a dialog that was open is closed again on the next request, and its submit meets no dialog. Put the target in the form (hidden fields, or `dj-value-*` attributes on the button) and let the handler read it from its parameters, or reopen the dialog from them before it acts. The URL is read again by `handle_params()` on every POST, so state that lives in the query string (a filter, a scope, `?tab=`) needs nothing extra.

### Embedded views over the HTTP fallback

An event that comes from inside a `{% live_render %}` child carries the child's `view_id`. Over the page-POST fallback the request renders the page once to register its children, then runs the event on the child, and answers with an `embedded_update` holding the child's own HTML, the frame the WebSocket and SSE transports send. Authorization and parameter checks are the page's own, applied to the child: the page's view-level and object permission, the child's own view-level auth and object permission (checked when the page registers it), `@permission_required` on the handler, `@event_handler` and the handler's parameter policy.

A child's id has to be the same on the page GET and on the POST that follows, and has to name the same child even when the page changed in between. Over HTTP an auto-assigned id, on either exposure policy and at any depth of nesting, is therefore named for what the child is, `child_<12 hex digits>` from its view path and the arguments of its `{% live_render %}` tag (a digest keyed with `SECRET_KEY`, so the id does not let a client confirm guesses about the arguments; it is the same in every process) (the process-wide counter used over a socket never repeats between requests, and a position in the render would point at a different row once the list changed). Two tags with the same view and arguments get `_2`, `_3` suffixes. A child pinned with `view_id="..."`, and a sticky child, keep their own ids.

So a list of children stays addressable while it changes: a row added in front of it in another tab leaves every row's id as it was, and an event for a row that has gone is refused (`Embedded view not found`) rather than run on a neighbour. The arguments must give the same value on both requests: scalars, model instances (by primary key), and containers of them do. An argument that is some other object counts by its type only, and one that changes between the GET and the POST (a timestamp) makes the child unreachable until the page is reloaded. Pin such a child with `view_id="..."`.

What carries over and what does not:

- A routed child is re-created on each request, as it is on every parent render over HTTP: its state does not accumulate between events (two `inc` events on a counter child both answer `count=1`). The one exception is a sticky [explicit-exposure](../state/explicit-exposure.md) child: it keeps its `persist="server"` fields between POSTs (stored as above), and everything else in it starts again from `mount()`. Use the WebSocket or SSE transport for a child that keeps the rest of its state.
- Each event re-renders the page once to register its children: a second `get_context_data` and a mount per child. Fine for a page; worth knowing for a page with many children.
- An explicit page's explicit children are routed, as a legacy page's legacy children are. The POST re-mounts the child under its own request, so the child's view auth (including what only its `post()` runs), its object permission (again after the handler, as over a socket), its identity (session, user, tenant, route, slot and inputs) and its state binding are all checked against that request: the socket runtime's event checks. An id that names no child of the page, and a mixed-policy pair (an explicit page's legacy child, or a legacy page's explicit child), are refused with `{"error": "Embedded view not found"}`.
- Views mounted beside the page view (lazy and batched views, see [Several LiveViews on One Page](multiple-views.md#transports)) are live over a WebSocket and over the SSE transport, which hosts them as views of its own. The page-POST fallback (a browser without `EventSource`) hosts an attribute-form `dj-lazy` view whose exposure policy matches the page's: it is hydrated with a page POST, and its events are routed like an embedded child's. An explicit one keeps exactly its `persist="server"` fields between POSTs; its other state starts again from `mount()` (#4174). Any other view beside the page view is not hydrated there: the client reports it (`djust:error`, `code: "view_unavailable"`), and an event from inside one is refused instead of being posted to the page. A `{% live_render ... lazy=True %}` child is an embedded child: its slot is filled on the page GET, and an event from it mounts that child again on the POST.

## Behavior Differences

| Feature | WebSocket | SSE | Stateless page POST |
|---------|-----------|-----|---------------------|
| Connection | persistent | a stream + one POST per event | one POST per event |
| The view between events | one live object | one live object, in one process | built again for each event from `persist="server"` state |
| Answer to an event | patches | patches | patches when the page is reproducible, else the whole page |
| Server push, ticks | yes | yes | no (`dj-poll`) |
| Across processes | the socket stays on its process | needs sticky routing | any process |
| When it is used | default | `use_websocket: False`, or after the WebSocket gives up, if mounted | whenever neither of the others can carry the event |

## Example: HTTP-Only LiveView

```python
# views.py
from djust import LiveView
from djust.decorators import event_handler, state

class CounterView(LiveView):
    template_name = 'counter.html'

    # Each POST rebuilds the view from its saved state.
    count = state(0)

    @event_handler
    def increment(self):
        self.count += 1

    @event_handler
    def decrement(self):
        self.count -= 1
```

```html
<!-- counter.html -->
<!DOCTYPE html>
<html>
<head>
    <title>Counter (HTTP Mode)</title>
</head>
<body>
    <div dj-root>
        <h1>Counter: {{ count }}</h1>
        <button dj-click="increment">+</button>
        <button dj-click="decrement">-</button>
    </div>
</body>
</html>
```

## Testing HTTP Mode

1. **Set the configuration**:
<!-- Normal markdown: the fence sits inside a numbered list, so it is
     indented. The checker does not dedent before parsing. -->
<!-- doc-snippet-check: skip -->
   ```python
   # settings.py
   DJUST_CONFIG = {
       'use_websocket': False,
   }
   ```

2. **Run the server**:
   ```bash
   python manage.py runserver
   ```

3. **Check browser console** (with `DEBUG=True` and `globalThis.djustDebug = true`):
   - Should see: `[LiveView] WebSocket disabled, using SSE transport directly`
   - In a browser without `EventSource`: `[LiveView] HTTP-only mode (use_websocket: false)`
   - No WebSocket connection attempts

4. **Test interactions**:
   - Click events trigger HTTP POST requests to `/djust/sse/<session>/message/`
   - Check the Network tab in DevTools: one open `EventSource` stream, plus one POST per event

## Performance Considerations

### WebSocket Mode (Recommended for Production)
- ✅ Lower latency
- ✅ Persistent connection
- ✅ Better for frequent updates
- ✅ Lower server load

### HTTP modes
- ✅ Simpler infrastructure, no WebSocket configuration
- ✅ Easier debugging (every event is a request in the Network tab)
- ✅ The stateless page POST needs no sticky routing and no shared process state
- ⚠️  Higher latency: a request per event
- ⚠️  More server work per event: the page POST mounts the view again, and renders it twice when it answers with patches
- ⚠️  No server push over the page POST

## Automatic Fallback

If the WebSocket exhausts its reconnect attempts, djust switches to the SSE transport automatically whenever the browser has `EventSource`. The client does not know whether the SSE endpoint is mounted: without `include(sse_urlpatterns)` its stream GET gets a 404, the client marks the transport disabled and adds `dj-disconnected`, and events do nothing.

## Troubleshooting

### Events not working in HTTP mode

Check:
1. `sse_urlpatterns` is mounted (see [Mount the SSE endpoint](#mount-the-sse-endpoint)); the stream at `/djust/sse/<session>/` must not 404
2. Event handlers are decorated with `@event_handler`. Every transport, the page POST included, refuses an undecorated method
3. Browser console for errors
4. Django middleware allows POST requests

### WebSocket won't disable

Verify:
1. Configuration is loaded: `from djust.config import config; print(config.get('use_websocket'))`
2. Clear browser cache
3. Hard reload the page (Cmd+Shift+R / Ctrl+Shift+R)
