---
title: "LiveViews in AI Chat Apps (MCP Apps)"
slug: mcp-apps
section: guides
order: 14.2
level: advanced
description: "Serve interactive LiveViews inside AI chat clients as MCP Apps with push updates, multi-process state, static asset bundling, navigation, uploads, and consent-gated agent actions"
---

# LiveViews in AI Chat Apps (MCP Apps)

[MCP Apps](https://modelcontextprotocol.io/docs/extensions/apps) lets an MCP
tool render an interactive page inside an AI chat client. `djust.mcp.apps`
serves any `LiveView` that way — its handlers, templates, forms, uploads,
server pushes, and authorization checks stay as they are.

This is separate from the [MCP server](mcp-server.md) that helps an AI
assistant write djust code. Here you publish your own interactive views to
users inside an AI chat host.

## Serve a view

Install version 2 of the MCP package (`pip install 'mcp[cli]>=2'`) and write a
small server:

```python
# shop_mcp.py
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "shop.settings")
django.setup()

from mcp.server.mcpserver import MCPServer

from djust.mcp.apps import add_live_view

server = MCPServer("shop")
add_live_view(
    server,
    "shop.views.OrderBoard",
    name="show_orders",
    description="Show the open orders of a customer.",
    stylesheets=["shop/app.css"],
)
server.run()
```

With version 1 (tested with 1.30), the server class is `FastMCP` from
`mcp.server.fastmcp`; everything else here is the same.

The tool's arguments are the named parameters of the view's `mount()`. Annotate
them (including flat list annotations such as `list[str]` or `List[str]`): the
annotations become the JSON schema the model sees.

```python
from djust import LiveView, state


class OrderBoard(LiveView):
    template_name = "shop/order_board.html"
    customer = state("")
    tags = state(default_factory=list)

    def mount(self, request, customer: str = "", tags: list[str] | None = None, **kwargs):
        self.customer = customer

    def handle_params(self, params, uri):
        raw = params.get("tags", [])
        self.tags = raw if isinstance(raw, list) else ([raw] if raw else [])
```

The tool also returns the visible text of the view's first render. The model
reads that text, and a client without MCP Apps support displays it as a clean
fallback.

The demo project includes a runnable example at `examples/demo_project/mcp_app.py`.

## How it works

A chat client renders the page inside a sandboxed iframe (`sandbox="allow-scripts"`).
By default its Content-Security-Policy allows no outbound network connections
(`connect-src 'none'`), and the page runs in an opaque origin with no cookies.

djust bridges the unchanged client over the host's MCP `tools/call` proxy. The
HTML shell served from `ui://djust/<name>` embeds `djust/client.min.js` plus a
small `WebSocket` stand-in (`djust/mcp-app-bridge.js`). Each frame travels over
an app-only `<name>_socket` tool to an in-process `LiveViewConsumer`, so events
pass through the exact same authorization, parameter validation, state guards,
and rate limits as on a normal web page.

## Push and streaming updates

Views that emit unsolicited updates from the server — `tick_every`,
`live_queries`, `LiveTaskMixin` / `@live_task`, `PresenceMixin`, or
`push_to_view()` — push live patches to the iframe without fixed-interval
polling:

- `add_live_view(..., push=None)` (the default) automatically detects reactive
  push views (`tick_every`, `live_queries`, `LiveTaskMixin`, `PresenceMixin`).
  Pass `push=True` to enable push for views that only receive external
  `push_to_view()` calls, or `push=False` to disable it.
- Each open connection exposes a subscribable MCP resource at
  `ui://djust/<name>/stream/{connection}`. When the view emits unsolicited
  frames, the server notifies subscribed MCP sessions via
  `notifications/resources/updated`.
- In parallel, the bridge keeps an event-driven `wait_ms` call parked on the
  server (woken immediately when a frame arrives or when the user clicks, so
  interactive events never wait behind a push channel) and enforces strict
  monotonic `seq` ordering across concurrent replies.
- Background work started from an event (`start_async`, `@background`) is
  always collected automatically. Set `poll_interval` only as a fallback for
  custom hosts that buffer long-lived calls and ignore resource notifications.

## Multi-process deployments

In multi-worker deployments behind a load balancer, configure
[`DJUST_STATE_STORE`](../state/state-store.md) (such as
`DatabaseViewStateStore`, `SealedSessionViewStateStore`, or a custom
`ViewStateStore`), or pass `state_store=` directly to `add_live_view()`:

```python
from djust.mcp.apps import add_live_view
from djust.state_store import DatabaseViewStateStore

add_live_view(
    server,
    "shop.views.OrderBoard",
    name="show_orders",
    description="Show open orders.",
    state_store=DatabaseViewStateStore(),
)
```

After each turn, djust checkpoints the view's reactive state, mount arguments,
URL, owner user ID, and session key into the configured store. When a subsequent
`<name>_socket` call lands on a different worker process, djust verifies the
caller's identity against the stored owner, re-opens the Django session,
rehydrates the LiveView state, and processes the incoming frames transparently.
Closing the connection deletes the checkpoint immediately.

## Static assets

Under the default MCP Apps CSP (`img-src 'self' data:; style-src 'self' 'unsafe-inline'`),
relative `/static/...` URLs cannot be fetched from the opaque iframe.

When `inline_static_assets=True` (the default):

- Stylesheets passed via `stylesheets=[...]` and relative `<link rel="stylesheet" href="/static/...">`
  tags in rendered HTML are automatically inlined as `<style>` blocks, with
  relative CSS `url(...)` assets bundled as `data:` URIs.
- Relative `/static/...` images (`<img src>`, `<source srcset>`) in initial
  renders and VDOM patches are automatically bundled as `data:` URIs up to
  `max_inline_asset_bytes` (default `262144`, 256 KiB).
- Only static files resolved by Django's `staticfiles` finders with an
  allowlisted safe media MIME type (PNG, JPEG, GIF, WebP, AVIF, SVG, ICO,
  WOFF2/WOFF/TTF/OTF, MP3/OGG/WAV/WEBM) are inlined; path traversal attempts
  and disallowed file types are skipped.
- For large media or external CDNs, keep absolute URLs and declare their
  origins via `csp={"resourceDomains": ["https://cdn.example.com"]}`.

## Navigation and file uploads

- **Same-view URL patching (`dj-patch` / `live_patch`)** works out of the box
  inside sandboxed opaque-origin iframes via a virtual history and URL shim in
  `mcp-app-bridge.js` — `handle_params(params, uri)` receives updated query
  parameters without throwing `SecurityError`.
- **Cross-view navigation (`dj-navigate` / `live_redirect`)** is locked down
  by default so the page cannot pivot to arbitrary views. Opt specific target
  views in with `allowed_views`:

```python
add_live_view(
    server,
    "shop.views.OrderList",
    name="show_orders",
    description="Browse and inspect orders.",
    allowed_views=["shop.views.OrderDetail"],
)
```

- **Chunked binary file uploads (`UploadMixin`)** work over the MCP bridge when
  `allow_uploads=True` (the default). The bridge frames binary upload chunks
  (`0x01` chunk, `0x02` complete, `0x03` cancel) as ordered `b64:` entries
  alongside `upload_register` / `upload_resume`, capped at 1 MiB per frame.
  Set `allow_uploads=False` to refuse upload frames for a given app.
- **External links** (`<a href="https://...">`) open through the host via
  `ui/open-link`.

## Bidirectional LLM context and consent-gated agent actions

Views can keep the hosting AI model informed of live state and optionally expose
explicit, user-approved actions (following ADR-002 / ADR-005):

### Publishing model context and chat messages

- Declare `mcp_context_fields = ("status_filter", "selected_id")` or override
  `get_mcp_context(self) -> dict | str` on your `LiveView`. Whenever the
  context changes, djust sends a debounced `ui/update-model-context` request to
  the host.
- Call `push_mcp_context(self, {...})` or `send_mcp_message(self, "Summary ready")`
  inside an event handler to push context snapshots or post a chat message
  (`ui/message`) directly from Python.

### Consent-gated `@agent_action`

Mark specific event handlers with `@agent_action` to register a companion
`<name>_act` tool that the AI model can invoke only with explicit user consent:

```python
from djust import LiveView, state
from djust.decorators import event_handler
from djust.mcp.apps import agent_action, push_mcp_context, send_mcp_message


class OrderBoard(LiveView):
    template_name = "shop/order_board.html"
    mcp_context_fields = ("status_filter", "count")

    status_filter = state("open")
    count = state(0)

    @agent_action(scope="click", description="Filter the visible orders.")
    @event_handler()
    def set_filter(self, value: str = "open"):
        self.status_filter = value

    @agent_action(scope="click", destructive=True, description="Archive all completed orders.")
    @event_handler()
    def archive_completed(self):
        self.count = 0
        send_mcp_message(self, "Completed orders archived.")
```

- **Fail-closed by default:** undeclared handlers are refused and audited.
- **Native consent UI:** before executing an unapproved action, the server
  pushes a `djust:mcp_consent_request` prompt to the live iframe, which opens
  an accessible native `<dialog>` showing the action, scope, reason, and
  parameters with **Deny** focused first.
- **Hierarchical scopes & caps:** scopes follow `read < navigate < fill < click < submit`.
  Users can grant **Allow once** or a time- and op-capped session grant
  (**Allow for 5 min**), and can click **Revoke agent control** at any time to
  immediately revoke the active envelope.
- **Destructive actions always prompt:** handlers marked `destructive=True`
  require fresh per-call confirmation even when a session grant is active.
- **Append-only audit log:** call `get_audit_log(server, "show_orders")` to
  inspect every requested, granted, executed, denied, revoked, and refused
  action with envelope ID, connection ID, subject user ID, and timestamp.
- Pass `agent_actions=False` to `add_live_view()` to disable `<name>_act`.

## Users

Without `get_user` the view runs anonymously, and a `login_required` view is
refused. An MCP server reachable by more than one person must identify the
caller from whatever authenticated the MCP request:

```python
from django.contrib.auth import get_user_model
from mcp.server.auth.middleware.auth_context import get_access_token

from djust.mcp.apps import add_live_view

User = get_user_model()


def current_user(context):
    token = get_access_token()
    return User.objects.get(username=token.subject) if token and token.subject else None


add_live_view(
    server,
    "shop.views.OrderBoard",
    name="show_orders",
    description="Show your open orders.",
    get_user=current_user,
)
```

Use what identifies the person (`subject`), not `client_id` (which identifies
the chat application shared across users). If your server accepts multiple token
issuers, validate the issuer as well.

`get_user` runs on every tool call and re-verifies the user through Django's
authentication backend, so a deactivated user becomes anonymous. A connection
opened by one user never answers another, including across workers via
`DJUST_STATE_STORE`. The page cannot pick an unallowlisted view, and `mount()`
must treat tool arguments as untrusted query parameters.

The view's own checks (`login_required`, `permission_required`,
`check_permissions`, object permissions) all run. ASGI middleware from
`ASGI_APPLICATION` (such as an IP allowlist) does not wrap the direct consumer
call — enforce transport-level policies on your MCP HTTP server instead.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `title` | `name` | The page's title. |
| `url`, `host` | `"/"`, first non-wildcard `ALLOWED_HOSTS` | What the view sees as `request.path` and host. URL kwargs come from `url`. |
| `stylesheets` | `()` | Static CSS files to inline in the app shell (relative `url(...)` assets are bundled automatically). |
| `get_user` | `None` | Returns the Django user for each tool call (sync or async). See [Users](#users). |
| `push` | `None` (auto) | Enable push/streaming updates without polling. Auto-detects `tick_every`, `live_queries`, `LiveTaskMixin`, and `PresenceMixin`. |
| `poll_interval` | `None` | Optional fallback polling interval in seconds for hosts without push/long-poll. |
| `inline_static_assets` | `True` | Automatically inline relative `/static/` CSS links, images, and CSS `url(...)` as data URIs. |
| `max_inline_asset_bytes` | `262144` | Maximum byte size per automatically inlined static asset (256 KiB). |
| `allowed_views` | `()` | Additional `LiveView` classes or dotted paths reachable via `dj-navigate` / `live_redirect`. |
| `allow_uploads` | `True` | Allow chunked binary file uploads (`UploadMixin`) over the MCP bridge. |
| `state_store` | `DJUST_STATE_STORE` | Explicit `ViewStateStore` for multi-process session rehydration. |
| `agent_actions` | `True` | Discover `@agent_action` handlers (`True`), opt in by name (`[...]`), or disable `<name>_act` (`False`). |
| `consent_timeout` | `0.0` | Optional seconds `<name>_act` waits for user confirmation in the iframe before returning `consent_required`. |
| `csp` | `None` | Extra origins to allow in the MCP Apps `csp` object, e.g. `{"resourceDomains": ["https://cdn.example.com"]}`. |
| `max_connections` | `32` | Maximum concurrent open views per worker. |

The host's theme arrives as `data-theme="light"` or `"dark"` on `<html>`, and
its CSS variables (`--color-text-primary` and others) are applied there too.

## Notes and host behavior

- **Double mount on initial tool call:** a view is mounted once to produce the
  text fallback returned to the model and once when the iframe opens. Keep
  `mount()` side-effect free, as for any LiveView.
- **Session lifecycle:** each connection owns a Django session deleted on
  teardown or after five minutes of inactivity. If a server process exits
  abruptly, `manage.py clearsessions` cleans up leftover rows.
- **Optional host capabilities:** `ui/update-model-context`, `ui/message`, and
  `resources/subscribe` degrade cleanly when a host client does not implement
  them (the bridge ignores rejected optional host calls and falls back to the
  event-driven `wait_ms` channel for push updates).
- **Verified in real Chromium:** `tests/playwright/test_mcp_app.py` exercises
  the bridge and server end-to-end inside a strict cross-origin sandboxed
  iframe under the MCP Apps default Content-Security-Policy (and accepts
  `MCP_APP_HOST_JS` to test against custom host bundles such as
  `@modelcontextprotocol/ext-apps`).
