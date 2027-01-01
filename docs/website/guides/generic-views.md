---
title: "Ready-Made List, Detail & Form Views"
slug: generic-views
section: guides
order: 5
level: beginner
description: "LiveListView, LiveDetailView, LiveCreateView, LiveUpdateView and LiveFormView: Django's generic views as LiveViews, with search, filters, sorting and paging in the URL"
---

# Ready-Made List, Detail & Form Views

*New in djust 2.0.*

`djust.generic` has the pages most applications start with, named after Django's generic
views and declared the same way. Use them first for a list, a record page or a form page, and
write a plain `LiveView` when the page is not one of those.

| Class | Page |
| --- | --- |
| `LiveListView` | Records, with search, filters, sorting and paging in the URL |
| `LiveDetailView` | One record, selected by the route |
| `LiveCreateView` | A form that creates a record |
| `LiveUpdateView` | A form that edits the record the route selects |
| `LiveFormView` | A page around any Django form |

## A working set of pages

```python
from djust.generic import LiveCreateView, LiveDetailView, LiveListView, LiveUpdateView

from .models import Project


class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "status", "owner"]
    search_fields = ["name"]
    filter_fields = ["status"]
    object_url = "project-detail"
    create_url = "project-create"


class ProjectDetail(LiveDetailView):
    model = Project
    display_fields = ["name", "status", "owner"]
    edit_url = "project-edit"


class ProjectCreate(LiveCreateView):
    model = Project
    fields = ["name", "status"]
    success_url = "project-list"


class ProjectEdit(LiveUpdateView):
    model = Project
    fields = ["name", "status"]
    success_url = "project-list"
```

<!-- doc-snippet-check: skip -->
```python
urlpatterns = [
    path("projects/", ProjectList.as_view(), name="project-list"),
    path("projects/new/", ProjectCreate.as_view(), name="project-create"),
    path("projects/<int:pk>/", ProjectDetail.as_view(), name="project-detail"),
    path("projects/<int:pk>/edit/", ProjectEdit.as_view(), name="project-edit"),
]
```

There is nothing else to write: each class has a default template. These examples are open to
everyone; see [Who may see what](#who-may-see-what) before you publish yours.

## Lists

The list keeps its state in the URL and nowhere else:

```
/projects/?q=api&status=open&sort=-name&page=2
```

So a filtered list can be bookmarked and shared, and Back and Forward walk through it. Typing
in the search box replaces the current history entry, so Back does not step through each
keystroke. The rows are queried on every render, so each render shows current data.

| Option | What it does |
| --- | --- |
| `model`, `queryset` | The records, as in Django. Override `get_queryset()` to scope them. |
| `list_display` | Columns: fields, `relation__field` paths, model attributes or methods, or `"__str__"`. |
| `search_fields` | Text fields the search box looks in. Every word typed must be in one of them. |
| `filter_fields` | Filters: a field with choices, a boolean, or a relation. |
| `filter_form_class` | A Django form for any other filter (below). |
| `sort_fields` | What the list can be sorted by. Default: each column that is a database field. |
| `ordering` | The order when the URL names none. |
| `paginate_by` | Rows per page, 25 by default. `None` shows every row. |
| `object_url`, `create_url` | URL names for a row's link and the "Add" link. |
| `actions` | Declarative bulk actions (method names, `@bulk_action`, or `BulkAction`). |
| `list_editable` | Columns in `list_display` editable inline per row. |
| `modal_fields`, `modal_form_class` | Fields or `ModelForm` for an in-page create/update modal or drawer. |
| `modal_mode`, `modal_param` | `"modal"` (default) or `"drawer"`; URL parameter name (`"modal"`). |
| `context_object_name` | A second name for `object_list`. |
| `search_param`, `sort_param`, `page_param` | The URL's names: `q`, `sort`, `page`. |

Only what you declare works. A URL that sorts on another field, or names a status that does
not exist, shows a message, and the rest of the URL still applies. Declaring a sensitive field
(`password`, or a name in `DJUST_SENSITIVE_FIELDS`) as a column, filter, sort or search field
is refused, because sorting or filtering by a secret reveals it.

A relation in `filter_fields` offers only the records your rows refer to, so the filter does
not list customers or colleagues that this person cannot see.

### Other filters

Declare a form whose field names are the lookups they apply:

```python
from django import forms
from djust.generic import LiveListView

from .models import Project


class ProjectFilters(forms.Form):
    due__gte = forms.DateField(
        required=False, label="Due from", widget=forms.DateInput(attrs={"type": "date"})
    )


class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "due"]
    filter_form_class = ProjectFilters
```

For a filter that is not one lookup, override `filter_queryset(queryset, filters)`; `filters`
holds the cleaned values that were set. `search_queryset(queryset, query)` replaces the
search, for example with PostgreSQL full-text search. `get_cell(obj, name)` returns what a cell
shows.

### Bulk actions

Declare `actions` on `LiveListView` using method names, `@bulk_action`, or `BulkAction`.
Each selected record is re-queried through `get_queryset()` and authorized via
`has_object_permission()` (or `authorize_bulk_object(action_name, obj)`) before the action
runs:

```python
from djust.generic import LiveListView, bulk_action

from .models import Project


class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "status", "owner"]
    actions = ["mark_done", "delete_selected"]
    login_required = True

    def get_queryset(self):
        return super().get_queryset().filter(team__members=self.request.user)

    def has_object_permission(self, request, obj):
        return obj.owner_id == request.user.pk

    @bulk_action(label="Mark finished")
    def mark_done(self, queryset):
        updated = queryset.update(status="done")
        return f"Marked {updated} project(s) finished."

    @bulk_action(
        label="Delete selected",
        confirm="Delete the selected projects?",
        permission="projects.delete_project",
    )
    def delete_selected(self, queryset):
        count, _ = queryset.delete()
        return f"Deleted {count} project(s)."
```

Unauthorized records are never passed to the action handler: if some selected records fail
`has_object_permission()`, only the authorized subset is updated and the skipped count is
reported; if none are authorized, `PermissionDenied` is raised.

### Inline row editing

Declare `list_editable` with fields from `list_display` to edit individual rows in place.
Clicking **Edit** (or **Quick edit** when modal editing is also enabled) switches that row to
inline controls validated by a Django `ModelForm` restricted strictly to `list_editable`:

```python
from djust.generic import LiveListView

from .models import Project


class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "status", "urgent"]
    list_editable = ["status", "urgent"]
    login_required = True

    def save_inline_row(self, form):
        form.instance.updated_by = self.request.user
        return super().save_inline_row(form)
```

Both `start_inline_edit` and `save_inline_edit` re-fetch the record from `get_queryset()` and
check `has_object_permission()`. Override `get_inline_form_class()` to customize widgets or
validators.

### Modal and drawer create/update

Declare `modal_fields` (or `modal_form_class`) on `LiveListView` to create and edit records in
a native `<dialog>` modal (`modal_mode = "modal"`, the default) or slide-over drawer
(`modal_mode = "drawer"`):

```python
from djust.generic import LiveListView

from .models import Project


class ProjectList(LiveListView):
    model = Project
    live_queries = True
    list_display = ["name", "status"]
    modal_fields = ["name", "status"]
    modal_mode = "drawer"
    login_required = True

    def modal_form_valid(self, form, *, mode):
        if mode == "create":
            form.instance.owner = self.request.user
        return super().modal_form_valid(form, mode=mode)
```

The open state stays synced in the URL (`?modal=new` or `?modal=edit:<pk>`) alongside your
active search, filters, sort, and page, so dialogs can be bookmarked and closed with the
browser's Back button. With `live_queries = True`, saves immediately refresh other connected
viewers without closing another viewer's open dialog. Override `get_modal_form_class(mode)`,
`get_modal_title(mode, obj)`, or `can_create_modal()` to customize behavior.

Search matches with `icontains`, which reads every row the other filters leave, and uses the
first ten different words. For a large table, override `search_queryset()` to use an index. A
relation filter lists every record your rows refer to, so use one for owners or categories, not
for a relation with thousands of values.

## Who may see what

Access works as on any LiveView: `login_required`, `permission_required`,
`check_permissions()`, and `get_queryset()` for which rows a person may see.

```python
from djust.generic import LiveListView, LiveUpdateView

from .models import Project


class ProjectList(LiveListView):
    model = Project
    list_display = ["name", "status"]
    login_required = True

    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)


class ProjectEdit(LiveUpdateView):
    model = Project
    fields = ["name", "status"]
    success_url = "project-list"
    login_required = True

    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)
```

The detail and edit views look the record up in `get_queryset()`, check
`has_object_permission()` if you define it, and do both again before every event. A record that
is missing and one that is out of reach get the same 403. System check `djust.S013` reports an
edit view that has neither. It does not look at list and detail views, so scope those yourself:
without it, a detail view shows any record to anyone who can open the page.

## Forms

The three form views use [`FormMixin`](forms.md): fields are validated as they are filled in,
and `form_valid()` runs when the form is submitted and valid.

| Option | What it does |
| --- | --- |
| `form_class` | A Django form. The create and update views take a `ModelForm`, or `model` and `fields`. |
| `success_url` | Where a valid form goes: a URL name or path. |
| `cancel_url` | The "Cancel" link. |
| `submit_label`, `saved_message` | The button, and the message shown when the page stays. |

Without `success_url`, a saved record's `get_absolute_url()` is used. Without that, the page
stays and shows `saved_message`. Override `get_success_url()` to compute the destination.

To set a value the form does not offer, set it before the save:

```python
from djust.generic import LiveCreateView

from .models import Project


class ProjectCreate(LiveCreateView):
    model = Project
    fields = ["name", "status"]
    success_url = "project-list"
    login_required = True

    def form_valid(self, form):
        form.instance.owner = self.request.user
        super().form_valid(form)
```

`LiveFormView` saves nothing, as Django's `FormView` does not. Do the work in `form_valid()` and
call `super().form_valid(form)` to go to `success_url`.

## Your own look

**Your layout around every page.** The default templates extend `djust/generic/base.html`. Add
a template with that name to your project:

```html
{# templates/djust/generic/base.html #}
{% extends "base.html" %}
```

Your `base.html` needs a `content` block. The project's template directory has to come before
djust's, which it does when it is in `TEMPLATES["DIRS"]`.

**Your own template for one page.** Set `template_name`. A list template reads `object_list`
(or your `context_object_name`), `page_obj` and `is_paginated`:

```html
<div dj-root>
    <input type="search" value="{{ ui.search.value }}" dj-input="set_search">
    {% for project in object_list %}
    <article data-key="{{ project.pk }}">{{ project.name }}</article>
    {% endfor %}
    {% if page_obj.next_url %}<a href="{{ page_obj.next_url }}" dj-patch>Next</a>{% endif %}
</div>
```

`page_obj` holds `number`, `num_pages`, `count`, `start_index`, `end_index`, `previous_url`,
`next_url` and `pages`. `ui` holds what the default template draws: the title, columns, rows,
search, filters and errors. Copy `djust/generic/list.html` from the package as a starting point.

A detail template reads `object`; a form template reads what `FormMixin` provides, such as
`{% live_form view %}` and `success_message`.

**Your own events.** These are LiveViews, so add `@event_handler` methods, `state()` fields and
`get_context_data()` as usual. In a detail view, `self.object` is the current record, already
authorized for this event. A list view that overrides `handle_params()` must call
`super().handle_params(params, uri)`.

## Collaborative editing (`RecordLockMixin`)

Add `RecordLockMixin` before `LiveUpdateView` to show live editors
(`"Alice is editing this record"`) or enforce exclusive record locks with
built-in takeover and disconnect auto-release. `djust/generic/form.html`
renders the accessible banner and disables submit automatically when locked by
another editor. See [Record Locking in the Presence guide](presence.md#record-locking-recordlockmixin).

## Without a WebSocket

The pages also work in [HTTP-only mode](http-only-mode.md): events use the HTTP fallback, and
sort, filter and page links load their URL.

## See also

- [Forms](forms.md)
- [Navigation & URL state](navigation.md)
- [Authorization](authorization.md)
