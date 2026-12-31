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
view opened by one user does not answer another. The page reaches only
the view and the ones in `views`, each at a URL of your project. It can open
them with other arguments, as the model can, so `mount()` must treat them as it
treats a page's query parameters.

The view's own checks run (`login_required`, `permission_required`,
`check_permissions`, object permissions). ASGI middleware of your
`ASGI_APPLICATION`, such as an IP allowlist, does not: the consumer is run
directly.

## Images and styles

The sandbox lets the page load nothing by URL. djust brings what is needed:

- **Stylesheets** you list in `stylesheets` are put in the page, with the images
  they name. `<link>` tags in the template are not loaded.
- **Static images** in the template (`src`, `srcset`, `poster` and `url()` in a
  `style` attribute) are fetched over the same channel as events, once per
  page, before the page shows them. `{% static %}` works, also with hashed file
  names. A file may have up to 1 MB. Audio and video files work the same way.
- **Other images of your site**, such as uploads under `/media/`, are loaded
  from the site itself (`https://` and `host`). Allow it:
  `csp={"resourceDomains": ["https://shop.example.com"]}`. djust does not fetch
  them for the page, because it cannot know who may see them.

Only images, audio and video from your static files are given out, and only to
a page whose view is open.

## Uploads

[Uploads](uploads.md) work as on a web page: `allow_upload()` with its limits,
progress, previews and the upload hooks. The page sends a file as Base64 in tool
calls of at most about 700 KB each, so it is slower than on your site and passes
through the chat client. Keep `max_file_size` modest.

- A server or proxy in front of the MCP server must accept requests of 1 MB.
- With [several processes](#several-server-processes), uploads need the shared
  channel layer. An upload that is running when its process stops fails, and the
  page says so.
- An upload does not resume after the page was closed.
- A browser upload straight to a store (`uploadFilePresigned`) needs the store's
  origin in `csp`, as `connectDomains`, and a store that accepts the origin
  `null`.

## Links and navigation

The page has no address bar, so djust keeps the view's URL on the server.
`request.path`, `handle_params()` and `uri` work as on a web page, starting from
`url` and the tool's arguments. These lead somewhere:

- `dj-patch`, `live_patch()` and links to the URL of the view shown change the
  view's parameters and call `handle_params()`.
- `dj-navigate`, `live_redirect()` and links to another LiveView show that view,
  if you list it in `views`. Which view a URL shows, and with which arguments,
  comes from your URLconf. The view checks its user as it does on the site. If it
  refuses, the login page opens outside the chat and the page returns to the
  first view.
- Every other link opens outside the chat, through the chat client. So do links
  with `download`, `target="_blank"`, `rel="external"` or `data-no-navigate`,
  and clicks with a modifier key.

```python
add_live_view(
    server,
    "shop.views.OrderList",
    name="show_orders",
    url="/orders/",
    views=["shop.views.OrderDetail"],
)
```

Set `url` to the view's real URL if it has links. There is no history: a view
that needs a way back has to show a link.

## Actions the model may ask for

Name the event handlers of the view that the model may ask to run:

```python
class OrderBoard(LiveView):
    ...

    @event_handler()
    def mark_shipped(self, order: int, note: str = ""):
        """Mark an order shipped."""
        ...

add_live_view(
    server,
    "shop.views.OrderBoard",
    name="show_orders",
    actions=["mark_shipped"],
)
```

The model gets a tool for each, here `show_orders_mark_shipped`, with the
handler's named parameters and docstring. Calling it runs nothing. The page
shows the user what is asked: the first line of the docstring and every
argument. The handler runs when they press Approve, with the arguments they saw,
as the event the page would send: permissions, parameter checks and rate limits
apply. There is no way to skip the question.

The model is told whether the user approved, declined or did not answer. After
an approved action it also gets the text the page then shows. In a chat client
that runs one call at a time the model first hears that the user was asked, and
learns the answer when it calls again, or from the page's context update.

- A request can be approved for five minutes. A view shows one at a time.
- Make the arguments say what is acted on (`order=7`, not "the selected one"):
  the page can change between the question and the answer.
- Actions turn `live_updates` on, so that the page hears of a request.
- The model names the view by the id in the first line of the tool's result. The
  page must be open, and the tool call must come from the user who opened it.
- Each answer is logged by `djust.mcp.apps` at `INFO`, without the arguments.

The question protects the user only in a chat client that keeps `<name>_socket`
from the model, as the MCP Apps specification requires of tools with the
visibility `app`. A client that offers that tool to the model lets it send any
event of the view, with or without `actions`.

## Live updates

Updates that nobody clicked for (`tick_every`, `push_to_view`, presence, live
queries) reach the page as they happen. The page keeps one tool call open, and
the server answers it when there is something to show, or after 25 seconds. The
page then opens the next one.

This is on by itself for a view that sets `tick_every` or `live_queries`. For
one that is updated with `push_to_view` or presence, pass `live_updates=True`.
Other views make no calls while nobody uses them. Results of background work
started by an event (`start_async`, `@background`) always arrive this way.

Some chat clients run a page's tool calls one after the other. A click would
have to wait there until the open call ends, so the page notices, once, and
polls from then on: every `poll_interval` seconds, 2 by default.

A view that changes many times a second causes many tool calls. Keep
`tick_every` at a second or more.

## Several server processes

You can run the MCP server as several processes, on one machine or many, behind
a load balancer without session affinity. They need the same `SECRET_KEY` and
the same session store. Give them a shared channel layer (Redis) as well.

An open view lives in the process that opened it. When a call reaches another
one, that process checks the user, then hands the call over through the channel
layer. If the holder does not take the call within two seconds, for example
because its process was stopped, the view moves: the new process mounts it from
its saved state, runs `handle_restore()`, and sends the page a full render. The
page keeps going, so a deploy does not reset the views people have open. What
is restored is what survives [a reconnect of a web page](state-survival.md).

Closing a view in one process closes it in all of them. A user who is
deactivated, or whom `get_user` no longer returns, loses it everywhere with the
next call.

Without a shared channel layer the view moves with every call that reaches
another process. That gives the right result, but `mount()` runs each time, and
background work that is running when the view moves is lost. Use Redis if your
views start background work, take uploads or show live updates.

If a process takes a call and stops before it answers, the call fails and the
page mounts the view again from the start. djust does not repeat the call,
because its event may already have run.

## Options

| Option | Meaning |
| --- | --- |
| `title` | The page's title. Defaults to `name`. |
| `url`, `host` | What the view sees as `request.path` and the request's host. URL kwargs come from `url`. |
| `views` | Other LiveViews the page may move to. See [Links and navigation](#links-and-navigation). |
| `actions` | Event handlers the model may ask for. See [Actions the model may ask for](#actions-the-model-may-ask-for). |
| `stylesheets` | Static files to inline. The sandbox does not load your `<link>` tags. |
| `get_user` | Returns the Django user for a tool call. See [Users](#users). |
| `live_updates` | Show updates nobody clicked for as they happen. See [Live updates](#live-updates). |
| `poll_interval` | Seconds between polls where a call cannot stay open. 2 with `live_updates`, else off. |
| `csp` | Origins to allow, as the MCP Apps `csp` object, for example `{"resourceDomains": ["https://cdn.example.com"]}`. |
| `max_connections` | Views open at once (32). More are refused. |

The host's theme arrives as `data-theme="light"` or `"dark"` on `<html>`, and
its CSS variables (`--color-text-primary` and others) are set there too.

## What does not work yet

- **Web fonts.** The sandbox refuses them unless you allow their origin with
  `csp`. The page falls back to the next font in your `font-family`.
- **List arguments.** Each tool argument must be a single value.

A view is mounted twice for each tool call by the model: once for the text and
once for the page. Keep side effects out of `mount()`, as for any LiveView.

Each open view keeps two rows in the session store: a session of its own, and a
record that the server processes share. They are deleted when the page closes,
or after five minutes without a sign of life from the page. A server that stops
first leaves them, so that another process can continue the view;
`manage.py clearsessions` removes the ones nobody came back to.

Tested against the official host library (`@modelcontextprotocol/ext-apps`) in
Chromium, under the specification's default policy, and tried by hand in Claude
Desktop with an orders app like the one in the tutorial.
