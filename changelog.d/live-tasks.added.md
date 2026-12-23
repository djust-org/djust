- **Background tasks with progress, cancel and reattach, on Django Tasks.**
  Declare a function with `@live_task` and start it with `self.start_task()`
  from a view that uses `LiveTaskMixin`. It runs in your task worker, so a
  deploy of the web process does not end it. The page shows its progress live,
  can cancel it, and finds it again after a reload or in a second tab. Works
  with any Django Tasks backend; `pip install "djust[tasks]"` adds a
  database-backed one, and the `django-tasks` backport that Django 5.2 needs.
  Adds a table, so run `migrate`. See
  `docs/website/guides/live-tasks.md`.
