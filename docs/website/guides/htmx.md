---
title: "Add a LiveView to an htmx Page"
slug: htmx
section: guides
order: 6.95
level: intermediate
description: "Put one LiveView in an ordinary Django page that already uses htmx, and what happens when htmx swaps, boosts or restores the page around it."
---

# Add a LiveView to an htmx Page

You do not have to turn a page into a LiveView to use one. An ordinary Django page, with its htmx requests as they are, can hold a LiveView in one container. This suits a page where one part needs live updates or a lot of state (a chat, an order board, a multi-step editor) and the rest is served well by htmx.

This guide was tested with htmx 2.0. The view needs a WebSocket: a page with no page view of its own [cannot go live over SSE](multiple-views.md#transports).

## The page

```html
{% load static live_tags %}
<!doctype html>
<html>
<head>
  {% djust_client_config %}
  {% csrf_token %}
  <script src="{% static 'htmx.min.js' %}" defer></script>
  <script src="{% static 'djust/client.js' %}" defer></script>
</head>
<body>
  <button hx-get="/orders/latest/" hx-target="#latest">Load latest</button>
  <div id="latest"></div>

  <div id="board" dj-view="shop.live.OrderBoard" dj-lazy>Loading…</div>
</body>
</html>
```

- `dj-lazy` makes the container a view beside the page instead of the page itself. It connects when it scrolls into view; [other triggers](multiple-views.md) are `click`, `hover` and `idle`.
- Give the container an `id`. It is the view's address on the socket.
- What you write inside the container shows until the view's first render replaces it.

## Start a session in the page's view

A LiveView keeps its state under the visitor's session. A signed-in visitor has one. An anonymous visitor may not, and a socket cannot set the cookie, so the page has to:

```python
from django.shortcuts import render


def orders(request):
    if not request.session.session_key:
        request.session.create()
    return render(request, "orders.html")
```

Without it the view does not mount, and the server logs that it "has no session to keep its state in".

## Who owns which HTML

| HTML | Changed by |
|---|---|
| Outside the container | htmx, as before |
| Inside the container | djust |
| Inside a `dj-update="ignore"` element in the container | htmx or your own script |

If htmx swaps content into a part of the view that djust renders, the next update of the view can overwrite it. Give htmx a target of its own:

```html
<a hx-get="/orders/{{ order_id }}/history/" hx-target="#history">History</a>
<div id="history" dj-update="ignore"></div>
```

`hx-*` attributes work in a view's template: djust tells htmx about the elements it renders and about the ones whose `hx-*` attributes it changes.

## When htmx changes the page

| What happens | What the view does |
|---|---|
| A swap elsewhere on the page | Nothing: it stays connected and keeps its state |
| A swap brings in a new `dj-view` `dj-lazy` container | The view in it mounts |
| A swap removes the container | The view is closed on the server after about a second |
| A swap replaces the container with one of the same `id` | The new container gets a new view |
| An `hx-boost` link to another ordinary page | The views of the new page mount |
| An `hx-boost` link to or from a page that is itself a LiveView | The browser loads the page in full |
| Back or Forward, restored by htmx | The view mounts again |

A view that mounts again starts from `mount()`, except for [state you persist](state-survival.md). Keep what must outlive the page in the database.

An `hx-boost` form that posts from a LiveView page is not handled. Put `hx-boost="false"` on it, or handle the form [in the view](forms.md).

## Update the view after an htmx request

An htmx request runs in an ordinary Django view. To tell the LiveView that something changed, push to it:

```python
from django.http import HttpResponse
from djust import push_to_view


def add_order(request):
    Order.objects.create(number=request.POST["number"])
    push_to_view("shop.live.OrderBoard", handler="refresh")
    return HttpResponse("Added")
```

`refresh` is an [event handler](../core-concepts/events.md) of `OrderBoard`. The push reaches everyone who has the board open. With more than one server process it needs a [shared channel layer](scaling.md).
