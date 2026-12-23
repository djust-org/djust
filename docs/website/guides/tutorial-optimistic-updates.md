---
title: "Tutorial: Optimistic UI updates with JS Commands"
slug: tutorial-optimistic-updates
section: guides
order: 44
level: intermediate
description: "Build a todo list where toggling a todo's done state flips the UI instantly, before the server has seen the click. The server confirms the guess, and djust undoes it when the server says no, the event is dropped or no answer comes."
---

# Tutorial: Optimistic UI updates with JS Commands

The cheapest way to make a UI feel fast is to lie a little. When the
user clicks "Like", flip the heart immediately — don't wait the
80 ms it takes the WebSocket round-trip to confirm. If the server
later disagrees (rate-limited, deleted, permission-denied), correct
the UI then. Most of the time it won't disagree, so most of the
time the lie holds and the click feels instant.

djust does this with a [JS Command](js-commands.md) chain on
`dj-click` that changes a [browser-local value](js-commands.md#browser-local-state):

- `toggle_local("done", optimistic=True)` flips the value in the
  browser **immediately**, before anything goes over the WebSocket.
  Every element bound to the value follows.
- `push(...)` then sends the event to the server, which runs the
  handler and re-renders.
- djust ties the two together. When the server answers, the value
  becomes what the server rendered. When the event fails, is
  dropped or gets no answer, the old value comes back.

> **Not `@optimistic`.** djust 1.x had a `djust.decorators.optimistic`
> marker that no client code read; djust 2.0 removed it (#4006). Use a
> JS Command chain as shown here.

By the end of this tutorial you'll have a todo list where:

- **Toggling a todo's done state flips the checkbox + line-through
  immediately.** No spinner, no delay.
- The server still updates the DB, and its re-render confirms the
  flip.
- **Locked todos can't be toggled.** The click still flips
  instantly, and it goes back with a flash message a round-trip
  later. The user sees a brief incorrect state and then the truth.
- **A lost click does not leave its guess on the screen.** If the
  connection drops or the handler fails, the row flips back.

| You'll learn | Documented in |
|---|---|
| JS Command chains on `dj-click`, and `push()` | [JS Commands](js-commands.md) |
| Browser-local values and optimistic writes | [Browser-local state](js-commands.md#optimistic-writes) |
| When NOT to use optimistic updates | This tutorial |
| Reconciliation model (client guess → server authority) | This tutorial |

> **Prerequisites:** [Quickstart](../getting-started/first-liveview.md), the [search-as-you-type
> tutorial](tutorial-search-as-you-type.md) (sets up the
> event-handler vocabulary). Familiarity with `@event_handler` helps.

---

## When optimistic updates earn their keep

An optimistic update is a perf trick, not a correctness one. Use it when:

- The action's **result is determined by the event data alone** —
  toggling, liking, voting, marking-as-read. The server can't say
  anything the client doesn't already know.
- The **failure cases are rare** (rate limits, auth checks, race
  conditions). The cost of a brief wrong-then-right flicker is
  lower than the cost of every action feeling sluggish.
- The action is **idempotent or self-healing** — re-applying the
  server's authoritative diff has to land you in a consistent
  state regardless of the client's guess.

Don't use it when:

- The result depends on **server-side logic the client can't predict**
  (assigned-id, computed total, derived field).
- The failure case is **common** (e.g. a typeahead lookup that often
  returns no match — the user would see a flicker on every character).
- The user would be **confused by the flicker** more than helped by
  the speed (sensitive financial / medical confirmations).

---

## Step 1 — The model

Standard Django:

```python
# myapp/models.py
from django.conf import settings
from django.db import models


class Todo(models.Model):
    title = models.CharField(max_length=200)
    done = models.BooleanField(default=False)
    locked = models.BooleanField(default=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="todos",
    )

    class Meta:
        ordering = ["done", "-id"]
```

---

## Step 2 — The view

```python
# myapp/views.py
from djust import LiveView, state
from djust.decorators import event_handler
from djust.js import JS

from .models import Todo


def _toggle_chain(todo):
    # Flip the row's value in the browser now, then ask the server.
    chain = JS.toggle_local("done", optimistic=True)
    return chain.push("toggle_todo", value={"todo_id": todo.id}).to_json()


class TodoListView(LiveView):
    template_name = "todos.html"
    login_required = True

    todos = state(default_factory=list)

    def mount(self, request, **kwargs):
        self._refresh()

    def _refresh(self):
        self.todos = [
            {"id": t.id, "title": t.title, "done": t.done,
             "toggle": _toggle_chain(t)}
            for t in Todo.objects.filter(user=self.request.user)
        ]

    @event_handler
    def toggle_todo(self, todo_id: int = 0):
        # Scoped to the user: another user's todo id is "not found",
        # the same as an id that doesn't exist.
        todo = Todo.objects.filter(id=todo_id, user=self.request.user).first()
        if todo is None:
            self.put_flash("error", "That todo no longer exists.")
        elif todo.locked:
            self.put_flash("error", "That todo is locked.")
        else:
            todo.done = not todo.done
            todo.save()
        self._refresh()
```

The handler is what you would write without the optimistic flip. It
has no undo code: a locked todo keeps its `done` value, the template
renders that value, and the browser drops its guess.

---

## Step 3 — The template

```html
<!-- myapp/templates/todos.html -->
<div dj-root>
{% load djust_flash %}
{% dj_flash %}

<ul class="todos">
  {% for todo in todos %}
    <li dj-key="{{ todo.id }}" class="todo"
        data-dj-local='{"done":{{ todo.done|yesno:"true,false" }}}'>
      <button
        type="button"
        class="todo-toggle"
        aria-pressed="{{ todo.done|yesno:'true,false' }}"
        data-dj-local-bind='{"aria-pressed":"done"}'
        dj-click="{{ todo.toggle }}"
      >
        <span class="todo-check" aria-hidden="true"></span>
        <span class="todo-title">{{ todo.title }}</span>
      </button>
    </li>
  {% endfor %}
</ul>
</div>
```

The pieces that make the optimistic flip work:

| Piece | Role |
|---|---|
| `dj-root` on the outer `<div>` | Marks the reactive region. djust stamps `dj-view` onto it when it renders the page, and the client connects to that element. Without it the page renders but never connects, and no click reaches the server. |
| `data-dj-local='{"done":…}'` | Declares the row's value **from the server's state**. This is what the guess is checked against: after each answer, the row shows the value declared here. |
| `data-dj-local-bind` on the button | Derives `aria-pressed` from the value, so assistive technology hears the flip too. The template also renders the matching `aria-pressed` for the first paint. |
| `dj-click="{{ todo.toggle }}"` | A JSON command list runs in the browser instead of sending a plain event. The optimistic write belongs to the next `push` in the list. Building it in Python keeps the id valid JSON, and the template escapes it. |
| `dj-key="{{ todo.id }}"` | A stable key, so the diff matches rows by todo rather than by position when the list reorders (`ordering = ["done", "-id"]` moves a toggled todo). |

`data-dj-local` holds only a boolean here. To put text in it, follow the
[escaping rule](js-commands.md#limits-of-local-state) for JSON in attributes.

---

## Step 4 — The CSS

```css
.todo {
  display: flex;
  align-items: center;
  padding: 8px 12px;
  border-bottom: 1px solid var(--color-border, #e5e7eb);
  transition: opacity 0.15s;
}
.todo:has([aria-pressed="true"]) {
  opacity: 0.55;
}
.todo-toggle[aria-pressed="true"] .todo-title {
  text-decoration: line-through;
}
.todo-toggle {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: 1;
  background: transparent;
  border: 0;
  padding: 0;
  text-align: left;
  cursor: pointer;
}
.todo-check {
  display: inline-flex;
  width: 20px;
  height: 20px;
  align-items: center;
  justify-content: center;
  border: 1.5px solid var(--color-muted, #9ca3af);
  border-radius: 4px;
  font-weight: 600;
}
.todo-toggle[aria-pressed="true"] .todo-check {
  background: var(--color-accent, #10b981);
  border-color: var(--color-accent, #10b981);
  color: white;
}
.todo-toggle[aria-pressed="true"] .todo-check::after {
  content: "✓";
}
```

All of it comes from CSS on `aria-pressed`, so flipping the one
value updates everything the row shows. `opacity` and
`text-decoration` transitions are intentional — they
make the flip feel acknowledged without being abrupt. If you set
`transition: none`, the flip is sharper and the rare server-
correction is more visible.

---

## Step 5 — Try it, including the failure path

```python
# myapp/urls.py
from django.urls import path
from .views import TodoListView

urlpatterns = [path("todos/", TodoListView.as_view())]
```

Visit `/todos/` and click a few todos:

- Each click flips its row instantly. The round-trip then lands a
  server render that matches what the browser predicted, so nothing
  visibly changes on confirmation.
- Now mark one todo `locked` in the admin and click it. It flips
  instantly too. ~60 ms later the server's answer arrives, the row
  flips back and the flash message appears. The user sees a brief
  wrong state then the truth.
- Stop the server and click. The row flips, then flips back when the
  browser finds that the event was not delivered.

That brief wrong state is the design — an optimistic update can't
suppress it without holding every update for at least one
round-trip, which would defeat the purpose. If you need the flicker
hidden, use a plain `dj-click="toggle_todo"` handler and accept the
~80 ms baseline latency.

---

## What just happened, end to end

| What happens to the event | What the row shows |
|---|---|
| The handler saves the change | The guess, and then the server's value, which is the same: no visible change |
| The handler leaves the todo as it was (locked, deleted) | The server's value, a round-trip later |
| The handler raises, or a permission check or rate limit refuses the event | The value from before the click |
| The connection drops | The value from before the click, then whatever the reconnected page renders |
| No answer within 10 seconds | The value from before the click. A later answer still shows the server's value |

Quick repeated clicks are safe. Each click has its own guess, and the
answer to the first one does not disturb the second.

---

## Where to go next

- **More [JS Commands](js-commands.md)** for non-state
  optimistic UI (close a modal instantly, then save): `hide`,
  `show`, `transition` and the rest chain the same way. djust does
  not undo those: only `set_local` and `toggle_local` roll back.
- **Tell the user about a lost click.** An undone guess fires
  `djust:local-rollback` on the row, with the reason. See
  [Optimistic writes](js-commands.md#optimistic-writes).
- **Add a "Saving…" indicator** for actions where the optimistic flip
  isn't fully sufficient (e.g. server-assigned id). Show a small
  inline spinner from the optimistic flip until the server diff
  lands; hide on confirmation.
- **Rate limits** — `@rate_limit(rate=..., burst=...,
  on_exceed="drop")` drops excess events before the handler runs. The
  dropped click's guess is undone.
- **Reconciliation logging** — in dev, the [latency
  simulator](developer-tools.md) lets you add artificial WS
  delay to verify your optimistic UI handles real-world network
  conditions.
- **Don't optimistic over auth boundaries** — if the action requires
  the user to be logged in and you're not 100% sure they still are,
  leave it as a plain `dj-click="handler"` so the auth-redirect
  doesn't flicker through a fake "success" state first.

The recipe is a value the server declares, an optimistic write that
guesses its next state, and a `push()` that asks the server. It is the
same shape every "this should feel instant" interaction uses: likes,
votes, follows, mark-as-read, archive, star, mute.
