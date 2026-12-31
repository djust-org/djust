---
title: Shared Render
slug: shared-render
level: advanced
order: 11.45
---

# Shared Render

A scoreboard with 500 people watching looks the same to all of them. By default,
each push or data change still runs the queries and renders the template 500
times. Set `shared_render = True` and it happens once in each process:

```python
from djust import LiveView

class Scoreboard(LiveView):
    template_name = "scoreboard.html"
    live_queries = True
    shared_render = True

    def get_context_data(self, **kwargs):
        return super().get_context_data(games=Game.objects.filter(live=True), **kwargs)
```

It works with [live queries](live-queries.md) and with
[`push_to_view`](../advanced/server-push.md). A visitor's own click always renders for that
visitor.

## When to use it

Use it when the page depends on the database and on the view's own attributes,
and on nothing about the person who looks at it. Dashboards, scoreboards, auction
pages, status pages and public lists are good candidates.

In our test, a push to 40 viewers of a 200-row list took 860 ms of CPU time
without it and 110 ms with it. With one viewer there is nothing to gain.

## Who shares

Viewers share a render when they have the same view class, the same URL, the same
language, time zone and tenant, and the same value in every attribute of the
view. Someone who has moved to page 2 gets their own render, shared with
everybody else on page 2.

Each viewer still has their own permission check before they are sent anything,
their own handler call, and their own saved state.

## Pages about the visitor

djust checks each render that it shares. If the render reads something that
belongs to the visitor, that page is rendered for each visitor as before, and the
log says once why:

```
Scoreboard sets shared_render, but its render reads request.user: it is rendered for each viewer instead.
```

It does this when the code or the template reads:

- the user, their permissions, the session, cookies or headers;
- an object that a context processor supplies, such as `messages`;
- a CSRF token. A `{% csrf_token %}` in the page is enough. LiveView events do
  not need one, so remove it if the form is only submitted by an event.

The view is also rendered for each visitor if it has child components, embedded
views, [islands](islands.md), streams, uploads, `temporary_assigns` or `static_render`, or if an
attribute holds an object that djust cannot compare.

To show a small part that differs, such as the visitor's name, put it outside the
LiveView's root element, in the layout around it — or keep the outer page
personalized and share only the expensive region with
[`@island(..., shared=True)`](islands.md#shared-islands-sharedtrue).

## What djust cannot check

- **A user from somewhere else.** Some projects keep the current user in a
  thread-local or a context variable, set by a middleware. djust does not see a
  read from there. Do not set `shared_render` on a view that uses one, also not
  indirectly through a model manager. The same goes for a database that filters
  rows by user, such as PostgreSQL row-level security.
- **Work in `get_context_data()`.** It runs for one viewer only. Do not count
  visits there or write to the database. A render that changes the view's own
  attributes is noticed and not shared.
- **Random values and the clock.** Everybody gets the value of the first render.

## Never older data

A viewer only takes a render that started after the change that woke them, and
after their own last render. If there is none, they make one. A render is kept
for five seconds at most, in the memory of the process.
