# Ready-made list, detail and form views (djust 2.0+)

For a list, record or form page, start with `djust.generic`. Write a plain `LiveView`
only when the page is something else. No template is needed.

```python
from djust.generic import LiveCreateView, LiveDetailView, LiveListView, LiveUpdateView
from .models import Project

class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "status", "owner"]
    search_fields = ["name"]             # ?q=
    filter_fields = ["status"]           # ?status=  (choices, boolean or relation)
    object_url = "project-detail"        # URL name, given the pk
    create_url = "project-create"
    login_required = True

    def get_queryset(self):              # who sees which rows
        return super().get_queryset().filter(owner=self.request.user)

class ProjectDetail(LiveDetailView):
    model = Project
    display_fields = ["name", "status"]
    edit_url = "project-edit"
    login_required = True

    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)

class ProjectCreate(LiveCreateView):
    model = Project
    fields = ["name", "status"]          # never ownership fields
    success_url = "project-list"
    login_required = True

    def form_valid(self, form):
        form.instance.owner = self.request.user
        super().form_valid(form)         # saves, then goes to success_url

class ProjectEdit(LiveUpdateView):
    model = Project
    fields = ["name", "status"]
    success_url = "project-list"
    login_required = True

    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)
```

Rules:

- Search, filters, sort (`?sort=-name`), page, and modal/drawer state (`?modal=new` / `?modal=edit:<pk>`) live in the URL. Do not copy them into `state()`.
- Scope rows in `get_queryset()` on every view, not only the list.
- Bulk actions: `actions = [...]` + `@bulk_action(label=..., confirm=..., permission=...)`; every selected row is checked with `get_queryset()` + `has_object_permission()`.
- Inline row editing: `list_editable = [...]` (subset of `list_display`), with optional `save_inline_row(form)` / `get_inline_form_class()` hooks.
- Modal/drawer CRUD: `modal_fields = [...]` (or `modal_form_class`), `modal_mode = "modal" | "drawer"`, and `modal_form_valid(form, *, mode)` hook; compatible with `live_queries = True`.
- Other filters: `filter_form_class`, a form whose field names are lookups (`due__gte`).
- Own layout: add `templates/djust/generic/base.html` extending your base. Own page: `template_name`,
  reading `object_list`, `page_obj`, `is_paginated` (list) or `object` (detail).
- `LiveFormView` is for a form that is not a model; it saves nothing.

Full guide: [Ready-made views](../website/guides/generic-views.md).
