---
title: "Islands"
slug: islands
section: guides
order: 4.1
level: intermediate
description: "Give a region of the page its own queries, and update it without rendering the rest: lazy loading, polling, and refresh when its rows change"
---

# Islands

An island is a region of a LiveView's page that loads its own data and is
updated without the rest of the page. Use one for the slow chart, the busy
table or the panel that polls, so that they do not make every click on the page
pay for their queries.

An island is a method that returns the context of a small template:

```python
from djust import LiveView, state
from djust.decorators import event_handler
from djust.islands import island


class DashboardView(LiveView):
    template_name = "shop/dashboard.html"
    login_required = True

    period = state("week")

    @island("shop/_orders.html")
    def orders(self):
        return {"orders": Order.objects.for_period(self.period).select_related("customer")}

    @island("shop/_revenue.html", lazy=True, placeholder="shop/_revenue_wait.html", poll=30)
    def revenue(self):
        return {"rows": Order.objects.revenue_by_day(self.period)}

    @event_handler()
    def show(self, period: str):
        self.period = period

    @event_handler()
    def ship(self, order_id: int):
        order = Order.objects.get(pk=order_id)
        order.shipped = True
        order.save()
```

The page's template places each island by the method's name:

```html
<div dj-root>
    <h1>Orders this {{ period }}</h1>
    {{ orders }}
    {{ revenue }}
</div>
```

and the island's own template renders what the method returned:

```html
<!-- shop/_orders.html -->
<ul>
{% for order in orders %}
    <li>{{ order.customer.name }}
        <button dj-click="ship" dj-value-order-id="{{ order.id }}">Ship</button></li>
{% endfor %}
</ul>
```

Events in an island are ordinary events of the page's view, and the view's own
authorization covers them.

On Django 6.0 or newer, `@island("shop/dashboard.html#orders")` uses a
`{% partialdef orders %}` of the page's own file, so a small island needs no
file of its own.

## When an island loads again

djust keeps an island's markup and writes it again without calling the method,
until one of these happens:

| What happened | Example |
| --- | --- |
| A view value the method reads changed | `show()` sets `self.period`; both islands read it |
| A table the method or its template read was written in this view | `ship()` saves an `Order` |
| It was asked to | `self.orders.refresh()` in a handler, a `poll`, or a refresh button |

A refresh button needs no handler of yours:

```html
<button dj-click="refresh_island" dj-value-name="revenue">Refresh</button>
```

In the example, `ship()` changes no state of the page and the page's own
rendering reads no `Order`. So djust does not render the page at all:
`get_context_data()` does not run, and only the two islands are patched. When the
page has changed too, the page renders as usual and the islands that are
still current cost nothing.

What the method reads is found from its code: every `self.name` in it, and in
the methods and properties of the view that it calls. A name it builds at run
time (`getattr(self, name)`) cannot be seen, so list it:
`@island("...", depends_on=["period"])`.

Rows written elsewhere, by another visitor or a background job, are seen when the
view sets `live_queries = True` (see [Live queries](live-queries.md)): the page
refreshes, and of its islands only those that read the written table run their
queries again. Without it, use `poll`, or call `self.rows_changed()` from the
push or notification handler that tells the view.

## Lazy islands

With `lazy=True` the page is sent without the island's data. The island loads
when it scrolls into view, and from then on always loads after the event's
answer has been sent, showing what it had until the new data is there.

`placeholder` names the template shown until the first load. If that load
raises, the exception goes to the server log and the placeholder is
rendered again with `failed` set, so it can say so and offer another try:

```html
<!-- shop/_revenue_wait.html -->
{% if failed %}
    <p>Revenue could not be loaded.
       <button dj-click="refresh_island" dj-value-name="revenue">Try again</button></p>
{% else %}
    <p>Loading revenue…</p>
{% endif %}
```

A later load that fails keeps the last good markup.

### Load with the page: `stream=True`

A lazy island starts to load once the page has connected and the island is in
view. With `stream=True` it starts when the page is requested. The page is sent
at once with the placeholder, and the island follows at the end of the same
response:

```python
from djust import LiveView, state
from djust.islands import island


class StreamingDashboardView(LiveView):
    template_name = "shop/dashboard.html"
    login_required = True

    period = state("week")

    @island(
        "shop/_revenue.html",
        lazy=True,
        stream=True,
        stream_timeout=3,
        placeholder="shop/_revenue_wait.html",
    )
    def revenue(self):
        return {"rows": Order.objects.revenue_by_day(self.period)}
```

The islands of a page load at the same time and appear in the order they finish,
under ASGI and WSGI.

**Keep these loads short.** The browser starts djust when the whole response has
arrived, so the page shows its islands early but answers no click until the last
one is in. `stream_timeout` (5 seconds unless you set it) limits that wait: an
island that takes longer keeps its placeholder, and the connection loads it as any
lazy island. For a load that often takes seconds, leave `stream` off.

When the page connects, it keeps what it was sent: the island is not loaded again.
Its markup waits up to a minute in Django's default cache for that. With several
server processes, use a cache they share (Redis, Memcached or the database). With
the per-process default the connection may reach another process, which shows the
placeholder again and loads the island a second time.

Things to know about the method of such an island:

- It runs on a thread of its own, with its own database connections. Return the
  data; do not set state on `self` in it, as the connected page would not have it.
- A [`sync_turn_wrapper`](turn-middleware.md) is entered for it with the step
  `"render"` and no turn, because the request's transaction has ended by then.
- If it raises, the placeholder is rendered with `failed` set, as above.

A proxy that collects responses before it passes them on (nginx does unless
`proxy_buffering` is off) holds the page back until the last island is in.

An island that is not lazy loads with the page, and an exception in it is the
page's error.

By default the sync work of all WebSocket sessions in a process shares one
thread. A slow query in an island then does not delay the page or the answer,
but it does delay the events after it. Turn on
[`worker_threads`](deployment.md#more-than-one-core-per-process-worker_threads)
if your islands are slow.

## Shared islands (`shared=True`)

Whole-page [`shared_render = True`](shared-render.md) cannot share an
authenticated page whose outer shell displays `{{ user.username }}` or
`{% csrf_token %}`. Set `shared=True` on an individual `@island` to share its
render across viewers while keeping the outer page personalized:

```python
class DashboardView(LiveView):
    template_name = "shop/dashboard.html"
    login_required = True
    live_queries = [Order]
    live_queries_scope = ("tenant_id",)
    period = state("week")

    @island("shop/_leaderboard.html", shared=True)
    def leaderboard(self):
        return {"rows": Order.objects.top_products(self.period)}
```

- **Rendered once per process:** viewers with the same view class, address, view
  attributes, tenant, and locale reuse the cached island markup instead of
  re-running queries and template rendering.
- **Every attribute counts, not only those the method reads:** djust cannot see
  all that a method reaches through a helper function, so two views that differ in
  any attribute never share. Keep what belongs to one person off `self`
  (`{{ user }}` in the page's template is fine): with `self.owner_id =
  request.user.id` in `mount()`, the island is rendered for each viewer. An
  attribute djust cannot compare, such as a component, has the same effect, and
  logs a warning once.
- **Per-user authorization stays enforced:** every viewer still runs
  `login_required` and `check_permissions` on mount, events, and live-query
  refreshes.
- **Immediate invalidation:** any committed write to a table the island read
  invalidates the cached offer immediately; uncommitted `transaction.atomic()`
  reads are never published to other viewers.
- **Fail-closed safety:** if a `shared=True` island reads private request state
  (`request.user`, `request.session`, cookies, headers), reads another island,
  emits a CSRF token, or mutates view attributes, djust logs a warning once and renders it per viewer.

## Good to know

- **The method only loads.** Do not assign to `self` in it: it does not run on
  every turn. Change state in event handlers.
- **An island's template sees only what the method returned**, not the page's
  state, the request or the context processors. Return what it needs.
- **Select related rows yourself.** The page's automatic `select_related` does
  not look into an island's template.
- **Keep `dj-model` inputs in the page's template.** The list of fields the
  browser may write is read from there.
- **Place each island once.** One that is on the page twice, or whose template
  the page does not show, still updates, but the whole page renders for it. An
  island that is not lazy loads whether or not the page shows it.
- **Without a WebSocket or SSE connection** the server keeps no page between
  events, so every event loads all the islands, lazy ones included.
- **After a reconnect** lazy islands show their placeholder until they load again.
- **`handle_async_result()` on the view** runs for background loads too, with the
  name `island:<name>`, and may change the page, so the page renders with them.
- An island's name cannot also be a state field: `self.orders` is the island.

## Island or component?

Use a [component](components.md) for something you reuse, that has its own state
and events. Use an island when the data belongs to this page and the question is
when to load it. An island has no state of its own.
