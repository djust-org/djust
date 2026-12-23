---
title: "Background Tasks with Progress"
slug: live-tasks
section: guides
order: 4.5
level: intermediate
description: "Run long work in a Django Tasks worker, with live progress, a cancel button, and a page that finds the task again after a reload"
---

# Background Tasks with Progress

[`start_async()`](loading-states.md#background-work-with-start_async) runs work inside the web process. That suits a few seconds of work for the page that asked. It does not suit an export, an import or a long AI job: a deploy ends it, and a reload loses sight of it.

For those, use a **live task**. It is a [Django task](https://docs.djangoproject.com/en/stable/topics/tasks/), so it runs in a worker process that outlives the page. djust adds what Django Tasks leaves out: progress, cancelling, and a page that picks the task up again after a reload.

| | `start_async()` | `start_task()` |
|---|---|---|
| Runs in | the web process | a worker process |
| Survives a deploy of the web process | no | yes |
| Found again after a reload | no | yes |
| Can use `self` | yes | no: JSON arguments only |
| Needs | nothing | a worker, a migration |

## Setup

Live tasks work with any Django Tasks backend. This one uses the database:

```bash
pip install "djust[tasks]"
```

```python
# settings.py
INSTALLED_APPS = [
    # ...
    "djust",
    "django_tasks_db",
]

TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
```

```bash
python manage.py migrate
python manage.py db_worker   # the worker, beside your web server
```

**On Django 5.2** there is no built-in `django.tasks`. The `tasks` extra installs its official backport, `django-tasks`, and `@live_task` uses that; settings and code are the same. From Django 6.0 on, the built-in framework is used.

For live progress, the worker and the web processes need a channel layer they share, such as Redis (see [Deployment](deployment.md)). Without one the task still runs, and a [polling page](#without-a-shared-channel-layer) still shows it.

Without a `TASKS` setting, Django runs each task immediately, inside the event that started it. That is handy for a first try, but the page shows only the end result.

## A task and its page

<!-- doc-snippet: skip -->
```python
# orders/tasks.py
from djust import live_task

@live_task
def export(run, order_ids):
    path = open_export()
    for done, order_id in enumerate(order_ids, start=1):
        write_row(path, order_id)
        run.progress(done, len(order_ids), f"Order {order_id}")
    return {"url": publish(path)}
```

```python
# orders/views.py
from djust import LiveTaskMixin, LiveView
from djust.decorators import event_handler
from .tasks import export

class OrdersView(LiveTaskMixin, LiveView):
    template_name = "orders.html"

    @event_handler
    def start_export(self):
        ids = list(Order.objects.for_user(self.request.user).values_list("pk", flat=True))
        self.start_task(export, ids)
```

```html
<!-- orders.html -->
<button dj-click="start_export">Export</button>

{% if live_tasks.export %}
  {% include "djust/live_task.html" with task=live_tasks.export %}
  {% if live_tasks.export.status == "succeeded" %}
    <a href="{{ live_tasks.export.result.url }}">Download</a>
  {% endif %}
{% endif %}
```

`djust/live_task.html` is a progress bar with a Cancel and a Dismiss button. It has no styling of its own, only `dj-live-task` class names. Copy it to `templates/djust/live_task.html` to change it.

List `LiveTaskMixin` before `LiveView`, and put it on the page's own view, not on an embedded child view.

## Writing the task

- The function lives at module level and takes the **run** first. The other arguments and the return value must be JSON: pass ids, not model objects.
- `@live_task(queue_name="exports", priority=10)` takes the options of Django's `@task`.
- `run.progress(current, total, message)` reports. Call it as often as you like: it writes to the database at most every half second. Leave out `total` if you don't know it; the bar is then indeterminate.
- `run.check_cancelled()` stops a cancelled task without reporting. Use it before an expensive or irreversible step.
- `run.id` identifies this run and stays the same if the backend delivers it again, so it works as an idempotency key.
- An `async def` task uses `await run.aprogress(...)` and `await run.acheck_cancelled()`.

**Failing.** Raise `djust.live_tasks.TaskFailed("No orders to export")` to show the user that text. Any other exception shows "Something went wrong.", because its message may contain internals. Your task backend records the original either way.

**Progress inside a transaction.** Other processes cannot see a write until it commits. Call `run.progress()` outside `transaction.atomic()`, or commit in batches.

## What the page can do

| Call | Effect |
|---|---|
| `self.start_task(task, *args, key=None, **kwargs)` | Queue it, once the current transaction commits. If a task with that key is already active, return that one instead, so a double click is harmless. |
| `self.cancel_task(key)` | Cancel it. |
| `self.dismiss_task(key)` | Forget a finished task. |
| `self.live_tasks` | This page's tasks, by key. |
| `handle_task_finished(self, task)` | Override it for a one-off effect, such as a flash message, when a task ends while the page is open. |

In an `async def` handler, use `await self.astart_task(...)` and `await self.acancel_task(...)`.

`key` defaults to the function's name. Give each its own to run several at once, and loop over them in the template:

```python
self.start_task(export, [order.pk], key=f"export-{order.pk}")
```

```html
{% for key, task in live_tasks.items %}
  {% include "djust/live_task.html" with task=task %}
{% endfor %}
```

Each task has `key`, `status` (`queued`, `running`, `succeeded`, `failed` or `cancelled`), `active`, `current`, `total`, `percent`, `message`, `result`, `error`, `cancelling`, `stalled` and `can_cancel`.

Put what the page must show in the template, from `live_tasks`. `handle_task_finished()` is not called for a task that ended while no page was open.

## Cancelling

Cancelling is cooperative, because nothing can safely interrupt Python code from outside:

- A **queued** task never runs.
- A **running** task stops at its next `run.progress()` or `run.check_cancelled()`, which raises `TaskCancelled`. Clean up in a `finally` block. `except Exception` does not catch it.
- A task that never calls either runs to its end.

If a worker is killed, its task cannot say so. After five minutes of silence (`live_task_stall_after`, in seconds) the task counts as `stalled`, and cancelling it then ends it at once so it can be started again. If a task has quiet stretches longer than that, raise the value.

To the task backend, a cancelled task is a successful one that returned `None`.

## Who sees a task

A task belongs to the **view**, the **page's path** and the **user** (for an anonymous visitor, the session), and on a [tenant view](multi-tenant.md) to the tenant. The same user finds it after a reload, in a second tab, and from another device once logged in. Nobody else can see, cancel or dismiss it.

`/orders/1/` and `/orders/2/` therefore have separate tasks. To share them between the paths of one view, return a constant:

```python
class OrdersView(LiveTaskMixin, LiveView):
    def get_live_task_scope(self):
        return "orders"
```

An anonymous visitor's tasks are not carried over when they log in.

Results and messages are stored as plain text in the `djust_live_task_run` table. Store a reference to anything sensitive, not the thing itself.

## Without a shared channel layer

In [HTTP-only mode](http-only-mode.md), or when the worker and the web processes share no channel layer, let the page ask while a task is active:

```html
{% if live_tasks.export.active %}
  <div dj-poll="refresh_live_tasks" dj-poll-interval="2000"></div>
{% endif %}
```

## Cleaning up

There is one row per page, user and key, and starting a task again reuses it. `djust clear`, run on a schedule, deletes tasks that finished more than 7 days ago. Your task backend keeps its own records: for `django_tasks_db`, run `python manage.py prune_db_task_results`.

## Testing

Use Django's immediate backend, and check the page:

```python
@override_settings(
    TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}}
)
class ExportTest(TransactionTestCase):
    def test_export(self):
        client = LiveViewTestClient(OrdersView, user=self.user)
        client.mount()
        client.send_event("start_export")
        self.assertIn("Download", client.render())
```

On Django 5.2 the backend is `django_tasks.backends.immediate.ImmediateBackend`. In a plain `TestCase`, which never commits, wrap the event in `with self.captureOnCommitCallbacks(execute=True):`.
