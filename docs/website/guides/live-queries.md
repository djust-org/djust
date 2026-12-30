---
title: Live Queries
slug: live-queries
level: intermediate
order: 11.4
---

# Live Queries

A page with live queries refreshes when the data it shows changes, whoever
changed it: another visitor, a background task, the admin, or a management
command. You write no channel names, no signals and no push code.

```python
# settings.py
DJUST_CONFIG = {"live_queries": True}
```

```python
from djust import LiveView

class OrderBoard(LiveView):
    template_name = "orders.html"
    live_queries = True

    def get_context_data(self, **kwargs):
        return super().get_context_data(orders=Order.objects.filter(status="pending"), **kwargs)
```

Any `Order` saved anywhere in the project now reaches every open `OrderBoard`.

To watch it work, run the
[demo project](https://github.com/djust-org/djust/tree/main/examples/demo_project),
open `/demos/live-query/` in one window and the Django admin in another, and edit
a maintenance request in the admin.

## How it works

djust records which tables a view's renders read. With the setting on, it also
notices each write your project makes through Django's database connections.
When a write commits, the pages that read that table render again and send only
what changed.

- **After the commit.** A rolled-back write refreshes nothing.
- **Checked again.** Each refresh runs the view's own permission checks, as an
  event does. A visitor who has lost access is not sent the new rows.
- **Rendered per visitor.** Your QuerySet runs again for that visitor, so a
  filter on `self.request.user` keeps working.
- **By table, not by row.** A write to an order wakes every page that reads
  orders, also one that shows other orders. A page whose output is the same
  gets no changes.

## Choosing what wakes a page

`live_queries = True` watches every table the page reads. That can be more than
you want: a page that shows a user's name also reads the user table. Name the
models or tables to watch only those:

```python
class OrderBoard(LiveView):
    live_queries = [Order, "shop_shipment"]
```

If djust cannot tell which table a statement wrote or read (raw SQL that it does
not understand), a view with `True` refreshes to be safe. A view that names its
tables ignores such writes.

`live_queries_interval` is the shortest time between two refreshes of one page,
in seconds. It is `0.5` by default. Raise it for a table that is written all the
time; the last write is always shown.

```python
class Ticker(LiveView):
    live_queries = [Price]
    live_queries_interval = 2
```

## Rows you copied

QuerySets and cached properties that the view holds are read again for you. A
list you built yourself is a copy, and djust cannot rebuild it. Load it again in
`handle_live_change`:

```python
from djust import LiveView, state

class OrderBoard(LiveView):
    live_queries = True
    orders = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.load_orders()

    def load_orders(self):
        self.orders = list(Order.objects.filter(status="pending").values("number", "status"))

    def handle_live_change(self, tables):
        self.load_orders()
```

`tables` is a list of database table names, or `None` when djust could not tell.

## Views inside a page

A view embedded with `{% live_render %}` can set `live_queries` itself. The page
refreshes as one: the refresh runs on the page's own view, and
`handle_live_change` is called on each view that set `live_queries`. The
interval is the one of the page's view.

## Several processes

Turn the setting on in every process that writes the data, including task
workers and management commands. For a write to reach pages held by another
process, both must use the same channel layer, such as `channels_redis`:

```python
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": ["redis://localhost:6379"]},
    },
}
```

With the in-memory layer, or none, a write reaches the pages of its own process
only. Table names are all that travels between processes. No row data does.

## Scoping to a tenant or partition

By default, a write to `Order` wakes every open view watching `Order`. In
multi-tenant apps, declare `live_queries_scope` so only views whose scope
values match the committed write wake up:

```python
from djust import LiveView, state

class OrderBoard(LiveView):
    template_name = "orders.html"
    live_queries = [Order]
    live_queries_scope = ("tenant_id",)
    tenant_id = state(0)

    def mount(self, request, tenant_id, **kwargs):
        self.tenant_id = tenant_id

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            orders=Order.objects.filter(tenant_id=self.tenant_id), **kwargs
        )
```

- **Tuple or dict per-table specs:** `live_queries_scope = [(Order, "tenant_id"), (Comment, ("tenant_id", "thread_id"))]` or `{Order: ("tenant_id",)}` scopes each table independently.
- **Custom hook:** override `get_live_queries_scope(self)` to return `{"tenant_id": self.tenant_id}` (or a list of IDs, or `None` to fall back to unscoped).
- **`TenantMixin` integration:** `"tenant_id"` automatically falls back to `self._tenant.id` when `self.tenant_id` is not set directly.
- **Fail-closed fallback:** a write whose scope is not certain wakes every view of the table: unscoped bulk updates (`Order.objects.all().update(...)`), raw SQL without a top-level `AND` equality, `OR` predicates, and a scope column whose field class converts its values itself.
- **Moving a row:** `order.tenant_id = other; order.save()` is table-wide, so the page the row left refreshes too. A plain `order.save()` stays scoped when `order` was read from the database, by the scope it was read with. If another process has moved that row since, the page of its new scope is not told; read the row again (or lock it) before saving where rows move.
- **Separate worker processes:** if a Celery worker or management command writes rows without importing your LiveViews, list the scope columns in settings:

```python
DJUST_CONFIG = {
    "live_queries": True,
    "live_queries_scope_columns": ["tenant_id"],
}
```

Between processes, only opaque hashes of `(column, value)` travel over the
channel layer — never raw tenant IDs or row data.

## Bridging PostgreSQL `LISTEN/NOTIFY`

To wake `live_queries` views for writes that happen outside Django's ORM
(PostgreSQL triggers, `ON DELETE CASCADE`, or external writers), opt into the
PostgreSQL `LISTEN/NOTIFY` bridge:

```python
DJUST_CONFIG = {
    "live_queries": True,
    "live_queries_pg_notify": True,  # listens on channel "djust_live_queries"
    # Or map custom channels to default tables:
    # "live_queries_pg_notify": {"orders_changes": "shop_order"},
}
```

Payloads can be JSON (`{"table": "shop_order", "scope": {"tenant_id": 42}}`) or
a plain table name. Use `djust.db.pg_notify_trigger_sql(Order, scope_columns=("tenant_id",))`
in a migration's `RunSQL` step to generate an idempotent trigger that handles
`INSERT`, `UPDATE` (notifying both old and new scopes), and `DELETE` (including
`ON DELETE CASCADE`).

## What it does not see

- Writes the database makes by itself (triggers, `ON DELETE CASCADE`) and writes
  by external programs such as `psql`, unless bridged via
  `DJUST_CONFIG["live_queries_pg_notify"]` above or
  [database notifications](database-notifications.md).
- Writes to Django's session table, to database cache tables, and to the tables
  in `DJUST_IGNORED_WRITE_TABLES`.
- A login that only updates `last_login`.

For a write that it misses, push to the view and call `rows_changed()`, as in
[Best practices](BEST_PRACTICES.md).

## What it costs

With the setting off, nothing. With it on, each write adds its table name to a
set, and each open page that matches renders once per interval. The render is
the same work as an event on that page. A table that is written many times a
second and shown to thousands of visitors is a lot of renders: name the tables,
raise the interval, or show a summary instead. If the page looks the same to all
of them, [`shared_render = True`](shared-render.md) renders it once per process.

## Testing

Changes are reported after the commit, and Django's `TestCase` never commits.
Use `TransactionTestCase`, or `@pytest.mark.django_db(transaction=True)`, with a
[live page](testing.md):

```python
import pytest
from asgiref.sync import sync_to_async
from djust.testing import open_live_page

@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_the_board_follows_new_orders(settings):
    settings.DJUST_CONFIG = {"live_queries": True}
    page = await sync_to_async(open_live_page)("/orders/")
    async with await page.connect() as live:
        await sync_to_async(Order.objects.create)(status="pending", number="A-1")
        frame = await live.receive(("render",))
        assert "A-1" in str(frame)
```

## If a page does not refresh

1. Run `manage.py check`. [V039](error-codes.md) reports a view that sets
   `live_queries` while the setting is off.
2. If the write comes from another process, check that it has the setting and
   uses the same channel layer.
3. If the view holds a list, add `handle_live_change`.
