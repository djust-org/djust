---
title: "LiveViews in AI Chat Apps (MCP Apps)"
slug: mcp-apps
section: guides
order: 14.2
level: advanced
description: "Experimental: show a live view inside an AI chat client as an MCP App"
---

# LiveViews in AI Chat Apps (MCP Apps)

> **Experimental.** Names and behaviour may change in any release, and this is
> not covered by the API stability policy.

[MCP Apps](https://modelcontextprotocol.io/docs/extensions/apps) lets an MCP
tool show an interactive page inside an AI chat client. `djust.mcp.apps` serves
a LiveView that way. The view, its handlers and its template stay as they are.

This is separate from the [MCP server](mcp-server.md) that helps an AI
assistant write djust code. Here you build an MCP server for your own users.

New to MCP? Start with the tutorial,
[Show a LiveView inside an AI chat](tutorial-ai-chat.md).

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
them: the annotations are the schema the model sees.

```python
class OrderBoard(LiveView):
    template_name = "shop/order_board.html"
    customer = state("")

    def mount(self, request, customer: str = "", **kwargs):
        self.customer = customer
```

The tool also returns the text of the view's first render. The model reads
that, and a client without MCP Apps support shows it instead of the page.

The demo project has a working one: `examples/demo_project/mcp_app.py`.

## How it works

A chat client shows the page in a sandboxed iframe. By default its
Content-Security-Policy allows no connection, and the page has no cookies and
an origin of its own. A server can ask for a WebSocket origin to be allowed, but
the socket would still arrive with a foreign `Origin` and no session.

So djust uses the channel that is always there, the host's proxy for MCP tool
calls. The page holds the ordinary djust client and a small bridge that stands
in for `WebSocket`. Each frame goes out as a call to a second tool,
`<name>_socket`, which only the page may call. The MCP server's process runs an
ordinary LiveView consumer and returns its frames as the call's result. Events
pass the same authorization, parameter validation and rate limits as on a web
page.

## Users

Without `get_user` the view runs anonymously, and a `login_required` view is
refused. An MCP server that more than one person can reach must say who is
calling, from whatever authenticated the MCP request:

```python
def current_user(context):
    token = get_access_token()  # mcp.server.auth.middleware.auth_context
    return User.objects.get(username=token.subject) if token and token.subject else None

add_live_view(server, OrderBoard, name="show_orders",
              description="Show your open orders.", get_user=current_user)
```

Use what identifies the person (`subject`), not `client_id`: that names the chat
app, which many people share. If the server accepts more than one token issuer,
check the issuer too, because a subject is unique only within one.

It is called for every tool call. As on a web page, the user is then read back
through Django's authentication backend, so a deactivated user is anonymous. A
view opened by one user does not answer another. The page cannot choose the view
or its URL. It can open the view with other arguments, as the model can, so
`mount()` must treat them as it treats a page's query parameters.

The view's own checks run (`login_required`, `permission_required`,
`check_permissions`, object permissions). ASGI middleware of your
`ASGI_APPLICATION`, such as an IP allowlist, does not: the consumer is run
directly.

## Options

| Option | Meaning |
| --- | --- |
| `title` | The page's title. Defaults to `name`. |
| `url`, `host` | What the view sees as `request.path` and the request's host. URL kwargs come from `url`. |
| `stylesheets` | Static files to inline. The sandbox does not load your `<link>` tags. |
| `get_user` | Returns the Django user for a tool call. See [Users](#users). |
| `poll_interval` | Seconds between polls for updates nobody clicked for. Off by default. |
| `csp` | Origins to allow, as the MCP Apps `csp` object, for example `{"resourceDomains": ["https://cdn.example.com"]}`. |
| `max_connections` | Views open at once (32). More are refused. |

The host's theme arrives as `data-theme="light"` or `"dark"` on `<html>`, and
its CSS variables (`--color-text-primary` and others) are set there too.

## What does not work yet

- **Updates from the server** (`tick_every`, `push_to_view`, presence)
  arrive only with the page's next event, or with `poll_interval`. Background
  work started by an event (`start_async`, `@background`) is always collected.
- **Uploads** and **navigation** (`dj-navigate`, `dj-patch`, `live_redirect`).
  Links to other sites open through the chat client.
- **Relative URLs** in the template, such as images under `/static/`. Use
  absolute URLs and allow their origin with `csp`.
- **Several server processes.** An open view lives in one process, as with a
  WebSocket. If a call reaches another one, the page mounts again from the start.
- **List arguments.** Each tool argument must be a single value.

A view is mounted twice for each tool call by the model: once for the text and
once for the page. Keep side effects out of `mount()`, as for any LiveView.

Each view keeps a server session of its own. It is deleted when the page
closes, or after five minutes without a sign of life from the page. A server
that stops first leaves its sessions to `manage.py clearsessions`.

Tested against the official host library (`@modelcontextprotocol/ext-apps`) in
Chromium, under the specification's default policy, and tried by hand in Claude
Desktop with an orders app like the one in the tutorial.
