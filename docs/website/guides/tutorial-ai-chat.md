---
title: "Tutorial: Show a LiveView inside an AI chat"
slug: tutorial-ai-chat
section: guides
order: 50.5
level: beginner
description: "Ask Claude for a customer's orders and get a working order board in the conversation, with buttons that run your Python code. Five small files, no JavaScript, no web server."
---

# Tutorial: Show a LiveView inside an AI chat

Ask Claude "Show me the open orders for Acme", and an order board appears in
the conversation. Press **Ship**, and your Python code marks the order as
shipped. The board is an ordinary djust LiveView.

```
You:     Show me the open orders for Acme

Claude:  ┌──────────────────────────────────────────┐
         │ Orders for Acme                          │
         │ [ Open (3) ]  [ Shipped (0) ]            │
         │                                          │
         │ #1  Standing desk     $420.00   [ Ship ] │
         │ #2  Desk lamp x4       $96.00   [ Ship ] │
         │ #4  Whiteboard        $150.00   [ Ship ] │
         └──────────────────────────────────────────┘
         Acme has three open orders.
```

You will write five small files and connect them to Claude Desktop. You need to
know a little Python and Django. You don't need to know anything about AI
tools.

> **Experimental.** This uses djust's [MCP Apps support](mcp-apps.md), which may
> change in any release.

## Five words to know

| Word | Meaning |
| --- | --- |
| **MCP** | Model Context Protocol, a standard way for an AI chat app to use other programs. |
| **MCP server** | A program that offers things to a chat app. You will write one. Despite the name, it doesn't need a website: Claude Desktop starts it on your computer. |
| **Tool** | One thing the server offers, such as "show a customer's orders". The AI reads its name and description and decides when to use it. |
| **MCP Apps** | An addition to MCP that lets a tool show a page in the chat, not only text. |
| **FastMCP** | The class you use to write an MCP server in Python. It comes with the `mcp` package. |

Here is how they fit together:

```
You ask a question
   → Claude picks your tool, show_orders
      → your MCP server starts the LiveView
         → the board appears in the chat

You press Ship
   → the LiveView's ship() method runs on your computer
      → the board updates
```

## Before you start

You need:

- [Claude Desktop](https://claude.ai/download).
- [uv](https://docs.astral.sh/uv/getting-started/installation/), which runs
  Python programs and downloads the packages they need.

Make these folders and files. `__init__.py` stays empty.

```
orders-chat/
├── server.py
└── shop/
    ├── __init__.py
    ├── settings.py
    ├── models.py
    ├── views.py
    ├── static/shop/app.css
    └── templates/shop/order_board.html
```

## Step 1: Settings and an order

This is a small Django project. In `shop/settings.py`:

```python
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = "only-for-this-tutorial"
ALLOWED_HOSTS = ["localhost"]
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "channels",
    "djust",
    "shop",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "orders.sqlite3",
    }
}
TEMPLATES = [
    {
        "BACKEND": "djust.template.backend.DjustTemplateBackend",
        "APP_DIRS": True,
        "DIRS": [],
        "OPTIONS": {},
    }
]
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
STATIC_URL = "/static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
```

And in `shop/models.py`:

```python
from django.db import models


class Order(models.Model):
    customer = models.CharField(max_length=50)
    item = models.CharField(max_length=80)
    total = models.DecimalField(max_digits=8, decimal_places=2)
    shipped = models.BooleanField(default=False)
```

## Step 2: The LiveView

In `shop/views.py`:

<!-- doc-snippet-check: skip -->
```python
from djust import LiveView, state
from djust.decorators import event_handler

from .models import Order


class OrderBoard(LiveView):
    template_name = "shop/order_board.html"
    customer = state("")
    show = state("open")

    def mount(self, request, customer: str = "", **kwargs):
        self.customer = customer

    def get_context_data(self, **kwargs):
        orders = Order.objects.filter(customer__iexact=self.customer).order_by("id")
        return super().get_context_data(
            orders=orders.filter(shipped=self.show == "shipped"),
            open_count=orders.filter(shipped=False).count(),
            shipped_count=orders.filter(shipped=True).count(),
            **kwargs,
        )

    @event_handler()
    def ship(self, order_id: int):
        Order.objects.filter(pk=order_id, customer__iexact=self.customer).update(shipped=True)

    @event_handler()
    def tab(self, name: str):
        self.show = name
```

Nothing here mentions AI or chat. One line does an extra job, though:

<!-- doc-snippet-check: skip -->
```python
def mount(self, request, customer: str = "", **kwargs):
```

`customer: str` becomes the tool's input. When you ask about Acme, Claude fills
in `customer="Acme"`. That is why the type (`str`) matters.

## Step 3: The page

In `shop/templates/shop/order_board.html`:

```html
<div dj-root>
  <h1>Orders for {{ customer }}</h1>
  <nav>
    <button class="{% if show == 'open' %}on{% endif %}"
            dj-click="tab" dj-value-name="open">Open ({{ open_count }})</button>
    <button class="{% if show == 'shipped' %}on{% endif %}"
            dj-click="tab" dj-value-name="shipped">Shipped ({{ shipped_count }})</button>
  </nav>
  <ul>
    {% for order in orders %}
      <li dj-key="{{ order.id }}">
        <span>#{{ order.id }} {{ order.item }}</span>
        <b>${{ order.total }}</b>
        {% if order.shipped %}
          <em>Shipped</em>
        {% else %}
          <button dj-click="ship" dj-value-order-id="{{ order.id }}">Ship</button>
        {% endif %}
      </li>
    {% empty %}
      <li>Nothing here.</li>
    {% endfor %}
  </ul>
</div>
```

`dj-click="ship"` calls the `ship()` method, and `dj-value-order-id` gives it
the order's number.

Add some style in `shop/static/shop/app.css`:

```css
body { font: 15px system-ui, sans-serif; margin: 0; padding: 16px; color: #0b121e; background: #fff; }
h1 { font-size: 19px; margin: 0 0 10px; }
nav { display: flex; gap: 6px; margin-bottom: 8px; }
button { font: inherit; border: 1px solid #9aa693; background: #fff; color: #0b121e; border-radius: 7px; padding: 6px 14px; cursor: pointer; }
nav .on { background: #14432a; color: #fff; }
ul { list-style: none; margin: 0; padding: 0; }
li { display: grid; grid-template-columns: 1fr 80px 90px; align-items: center; gap: 10px; padding: 8px 0; border-top: 1px solid #d9dfd3; }
```

## Step 4: The MCP server

This file connects the LiveView to the chat. In `server.py`:

<!-- doc-snippet-check: skip -->
```python
# /// script
# requires-python = ">=3.12"
# dependencies = ["djust>=2.0.0rc10", "mcp[cli]>=1.30,<2"]
# ///
import os
import sys
from pathlib import Path

# Start Django.
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["DJANGO_SETTINGS_MODULE"] = "shop.settings"

import django

django.setup()

# Create the database, and some orders the first time.
from django.core.management import call_command

from shop.models import Order

call_command("migrate", run_syncdb=True, verbosity=0)
if not Order.objects.exists():
    Order.objects.create(customer="Acme", item="Standing desk", total="420.00")
    Order.objects.create(customer="Acme", item="Desk lamp x4", total="96.00")
    Order.objects.create(customer="Globex", item="Office chair", total="310.00")
    Order.objects.create(customer="Acme", item="Whiteboard", total="150.00")

# Offer the LiveView to the chat app.
from mcp.server.fastmcp import FastMCP

from djust.mcp.apps import add_live_view

server = FastMCP("shop")
add_live_view(
    server,
    "shop.views.OrderBoard",
    name="show_orders",
    title="Orders",
    description="Show a customer's orders, open and shipped.",
    stylesheets=["shop/app.css"],
)
server.run()
```

The part to remember is at the end:

- `FastMCP("shop")` makes an MCP server called "shop".
- `add_live_view(...)` turns the LiveView into a tool called `show_orders`. The
  `description` is what Claude reads to decide when to use it, so write it
  for a reader who can't see your code.
- `server.run()` waits for the chat app to ask for something.

The comment at the top tells uv which packages to download.

> **Why `mcp[cli]>=1.30,<2`?** Version 2 of the `mcp` package renamed `FastMCP`
> to `MCPServer`, and djust 2.0.0rc10 works only with version 1.

## Step 5: Run it once

In a terminal:

```bash
cd orders-chat
uv run server.py
```

The first run downloads the packages. Then **nothing more is printed, and the
program keeps running**. That is correct: it is waiting for a chat app. Press
Ctrl-C to stop it.

If you see an error instead, fix it now. It is easier to read here than in
Claude's log.

## Step 6: Connect Claude Desktop

Claude Desktop needs two full paths. Get them in the `orders-chat` folder:

| | Mac | Windows (PowerShell) |
| --- | --- | --- |
| Where uv is | `which uv` | `(Get-Command uv).Source` |
| Where the folder is | `pwd` | `(Get-Location).Path` |

In Claude Desktop, open **Settings > Developer > Edit Config**. It shows you a
file called `claude_desktop_config.json`. Open it in a text editor and add your
server, with your own two paths:

```json
{
  "mcpServers": {
    "orders": {
      "command": "/Users/you/.local/bin/uv",
      "args": ["run", "/Users/you/orders-chat/server.py"]
    }
  }
}
```

- If the file already has other settings, keep them. Add `"mcpServers"` beside
  them, or `"orders"` inside the `"mcpServers"` that is there.
- On Windows, write each `\` in a path as `\\`.

Save the file, **quit Claude Desktop completely**, and open it again. Closing
the window is not enough.

## Step 7: Try it

Start a new chat and ask:

> Show me the open orders for Acme

Claude asks whether it may use the tool. Allow it, and the board appears. Then:

1. Press **Ship** on an order. The Open count goes down.
2. Press **Shipped**. The order is there.
3. Ask "Which orders does Acme still have open?" Claude uses the tool again and
   gets the new list from your database.

## What just happened

- **Claude got the text, and you got the page.** The tool gives Claude the words
  on the board, so it can talk about them. A chat app that can't show pages
  shows the text instead.
- **The buttons skip the AI.** Pressing Ship goes from the page to your
  `ship()` method. Claude doesn't take part and isn't told.
- **`mount()` runs twice** each time Claude uses the tool, once for the text and
  once for the page. Only read data there. Change data in event handlers such
  as `ship()`.

## If something goes wrong

| What you see | What to do |
| --- | --- |
| Claude says it has no such tool | Quit Claude Desktop completely and open it again. Then check Settings > Developer, which shows whether "orders" is running. |
| The server failed or disconnected | Run Step 5 again and look for an error. Check that both paths in the config file are full paths. |
| `No module named 'mcp.server.fastmcp'` | Version 2 of the `mcp` package was installed. Check the comment at the top of `server.py`. |
| You get text and no board | Try a regular chat in an up-to-date Claude Desktop. Not every chat app, or every part of one, shows MCP Apps. |
| "Nothing here." | Check the customer's name. The sample customers are Acme and Globex. |
| It worked until you added a `print()` | Remove it. The server talks to Claude through its printed output, so other text can break the connection. Use `logging`. |

On a Mac, the server's log is `~/Library/Logs/Claude/mcp-server-orders.log`. To
start over with fresh orders, delete `orders.sqlite3`.

## Use it with your own project

You need only `server.py`. Put it beside your `manage.py`, and change three
things:

1. `DJANGO_SETTINGS_MODULE`: your settings.
2. The `add_live_view(...)` call: your view, and a name and description for it.
3. The packages in the top comment: add the ones your project needs.

Leave out the part that creates the database and the sample orders.

**Before other people use it,** decide who may see what. In this tutorial
nobody signs in, which is fine for a program only you can run. A server that
other people can reach must say who is asking. See
[Users](mcp-apps.md#users).

Uploads and links between pages don't work inside a chat yet. The full list is
in [What does not work yet](mcp-apps.md#what-does-not-work-yet).

## Where to go next

- [LiveViews in AI Chat Apps](mcp-apps.md): every option, and how it works inside.
- [Your First LiveView](../getting-started/first-liveview.md): the same kind of
  view on a web page.
- [Stream an AI response](tutorial-streaming-ai.md): the other way round, AI
  inside your own page.
