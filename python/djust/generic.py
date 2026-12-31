"""Ready-made list, detail and form views (Django's generic views, as LiveViews).

A working create / read / update page set::

    from djust.generic import LiveCreateView, LiveDetailView, LiveListView, LiveUpdateView

    class ProjectList(LiveListView):
        model = Project
        list_display = ["name", "status", "owner"]
        search_fields = ["name"]
        filter_fields = ["status"]
        object_url = "project-detail"     # a URL name, given the row's pk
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

The list's search, filters, sorting and page live in the URL (``?q=api&status=open&sort=-name&page=2``)
and nowhere else, so a list can be bookmarked, shared, and walked with Back and Forward.

Every view has a default template and works with one of your own. The names a template reads are
listed on each class. Authorization is the usual LiveView authorization (``login_required``,
``permission_required``, ``check_permissions()``) plus ``get_queryset()``, which decides the rows a
person may see; none of these views adds a permission of its own.
"""

from __future__ import annotations

import functools
import operator
from typing import Any, Dict, Generic, Iterable, List, Mapping, Optional, Sequence, Tuple, Type
from typing import TypeVar, Union
from urllib.parse import urlencode, urlsplit

from django import forms
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.core.paginator import Page, Paginator
from django.db import models
from django.shortcuts import resolve_url
from django.utils.text import capfirst

from djust._internal.transport import form_data_bounds as _form_data_bounds
from djust._internal.exposure.core import ProviderContract
from djust._internal.exposure.providers import provide_context_items
from djust._internal.transport.params_form import (
    _bindable,
    _cleaned_values,
    _error_messages,
    fallback_values,
)
from .decorators import event_handler
from .forms import FormMixin, ModelFormMixin, SingleObjectMixin, configured_queryset
from .live_view import LiveView

__all__ = [
    "LiveCreateView",
    "LiveDetailView",
    "LiveFormView",
    "LiveListView",
    "LiveUpdateView",
]

_ModelT = TypeVar("_ModelT", bound=models.Model)

_PROVIDER = "djust.generic"
#: The model's ``str()``, as a column (Django admin's spelling).
_STR = "__str__"
_ALL_LABEL = "All"
_MAX_SEARCH_LENGTH = 200
#: Each word is one more condition on the query; words past this many are not used.
_MAX_SEARCH_WORDS = 10


# -- reading declared field names ------------------------------------------------------


def _field_path(model: Type[models.Model], path: str) -> List[Tuple[Type[models.Model], Any]]:
    """``path`` (``"owner__email"``) as ``(model, field)`` hops; ``field`` is ``None`` for a
    last part that is an attribute of the model and not a field."""
    hops: List[Tuple[Type[models.Model], Any]] = []
    current: Any = model
    parts = path.split("__")
    for position, part in enumerate(parts):
        try:
            field = current._meta.pk if part == "pk" else current._meta.get_field(part)
        except FieldDoesNotExist:
            if position == len(parts) - 1 and hasattr(current, part):
                hops.append((current, None))
                return hops
            raise ImproperlyConfigured(
                "%s has no field or attribute %r (in %r)." % (current.__name__, part, path)
            ) from None
        hops.append((current, field))
        if position < len(parts) - 1:
            current = getattr(field, "related_model", None)
            if current is None:
                raise ImproperlyConfigured("%r in %r is not a relation." % (part, path))
    return hops


def _check_declared(
    view: Any, option: str, model: Type[models.Model], path: str, *, column: bool
) -> List[Tuple[Type[models.Model], Any]]:
    """The hops of a name the view declares in ``option``.

    Refuses a field djust never serializes (``password``, ``DJUST_SENSITIVE_FIELDS``): showing it
    would disclose it, and sorting or searching on it would disclose it a comparison at a time.
    ``column=True`` requires a database column at the end of the path.
    """
    from .serialization import _floor_field_readable, _floor_for_model

    where = "%s.%s" % (type(view).__name__, option)
    try:
        hops = _field_path(model, path)
    except ImproperlyConfigured as exc:
        raise ImproperlyConfigured("%s: %s" % (where, exc)) from None
    for (owner, _field), part in zip(hops, path.split("__")):
        if not _floor_field_readable(_floor_for_model(owner), part):
            raise ImproperlyConfigured(
                "%s names %r, a sensitive field that djust does not show." % (where, path)
            )
    if column and hops[-1][1] is None:
        raise ImproperlyConfigured("%s names %r, which is not a database field." % (where, path))
    return hops


def _walk_lookup(model: Type[models.Model], lookup: str) -> Tuple[bool, Any]:
    """``(names a sensitive field, last field)`` of a path that may end in lookups or transforms
    (``due__year__gte``)."""
    from .serialization import _floor_field_readable, _floor_for_model

    current: Any = model
    field: Any = None
    for part in lookup.split("__"):
        if current is None:
            break
        try:
            found = current._meta.pk if part == "pk" else current._meta.get_field(part)
        except FieldDoesNotExist:
            break
        if not _floor_field_readable(_floor_for_model(current), part):
            return True, found
        field, current = found, getattr(found, "related_model", None)
    return False, field


def _check_lookup(view: Any, model: Type[models.Model], lookup: str) -> None:
    """Refuse a filter on a sensitive field: which rows match would disclose its value."""
    if _walk_lookup(model, lookup)[0]:
        raise ImproperlyConfigured(
            "%s filters on %r, a sensitive field that djust does not show."
            % (type(view).__name__, lookup)
        )


def _order_discloses(model: Type[models.Model], seen: Tuple[Type[models.Model], ...] = ()) -> bool:
    """Whether sorting by a relation to ``model`` could reveal a sensitive field.

    Such a sort uses ``model``'s own ``Meta.ordering``. An ordering that is an expression this
    cannot read counts as one that could.
    """
    if model in seen:
        return False
    for entry in model._meta.ordering or ():
        path = (
            entry
            if isinstance(entry, str)
            else getattr(getattr(entry, "expression", entry), "name", None)
        )
        if not isinstance(path, str):
            return True
        sensitive, field = _walk_lookup(model, path.lstrip("-+"))
        related = getattr(field, "related_model", None)
        if sensitive or (related is not None and _order_discloses(related, (*seen, model))):
            return True
    return False


def _encodable(params: Mapping[str, Any]) -> Dict[str, Any]:
    """``params``, or none of them if they hold text that no URL or page can carry."""
    try:
        urlencode(params, doseq=True)
    except UnicodeEncodeError:  # a lone surrogate, which JSON can deliver
        return {}
    return dict(params)


def _field_label(model: Type[models.Model], path: str) -> str:
    if path == _STR:
        return str(capfirst(model._meta.verbose_name))
    owner, field = _field_path(model, path)[-1]
    name = path.rsplit("__", 1)[-1]
    if field is not None:
        return str(capfirst(getattr(field, "verbose_name", None) or name.replace("_", " ")))
    described = getattr(getattr(owner, name, None), "short_description", None)
    return str(described or capfirst(name.replace("_", " ")))


def _display_value(obj: Any, path: str) -> Any:
    """What a cell shows: a choice's label, Yes / No, a related object's ``str()``, else the value.

    Dates, numbers and text are returned as they are, so the template localizes and escapes them.
    """
    if path == _STR:
        return str(obj)
    *relations, name = path.split("__")
    for relation in relations:
        obj = getattr(obj, relation, None)
        if obj is None:
            return ""
    labelled = getattr(obj, "get_%s_display" % name, None)
    value = labelled if callable(labelled) else getattr(obj, name)
    if callable(value):
        if getattr(value, "alters_data", False):
            raise ImproperlyConfigured("%r changes data; it cannot be a column." % path)
        value = value()
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, models.Model):
        return str(value)
    return value


def _contract(view_class: type) -> ProviderContract:
    keys = set(view_class._djust_generic_keys)  # type: ignore[attr-defined]
    alias = getattr(view_class, "context_object_name", None)
    if alias and "object_list" in keys:
        keys.add(alias)
    return ProviderContract(_PROVIDER, rendered=frozenset(keys))


class _GenericViewMixin:
    """What the ready-made views share: the ``ui`` dict their default templates draw.

    ``ui`` is render-only. A template of your own can use it too; everything in it is
    derived again on each render.
    """

    _djust_generic_keys = frozenset({"ui"})
    _djust_injects_context = frozenset({"ui"})
    _djust_context_providers: Tuple[Any, ...] = (_contract,)
    #: Derived from the URL or from the event being handled, never saved with the view.
    _djust_unsaved_prefixes = ("_generic_",)

    #: The page heading; the default is derived from the model.
    title: Optional[str] = None

    def get_title(self) -> str:
        """The page heading."""
        return str(self.title or "")

    def get_ui(self) -> Dict[str, Any]:
        """The values the default template draws. Extend it with ``super().get_ui()``."""
        return {"title": self.get_title()}

    def _generic_context(self) -> Dict[str, Any]:
        return {"ui": self.get_ui()}

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context: Dict[str, Any] = super().get_context_data(**kwargs)  # type: ignore[misc]  # mixin: LiveView provides get_context_data()
        provide_context_items(self, context, _PROVIDER, self._generic_context())
        return context

    def get_cell(self, obj: Any, name: str) -> Any:
        """The value shown for ``name`` of ``obj``. Override it for a computed column."""
        return _display_value(obj, name)


# -- list ------------------------------------------------------------------------------


class LiveListView(_GenericViewMixin, LiveView, Generic[_ModelT]):
    """A list of records, with search, filters, sorting and paging kept in the URL.

    Declare ``model`` (or ``queryset``, or override ``get_queryset()``) and what the page offers::

        class ProjectList(LiveListView):
            model = Project
            list_display = ["name", "status", "owner"]
            search_fields = ["name", "owner__username"]
            filter_fields = ["status", "owner"]
            ordering = ["-created"]
            login_required = True

            def get_queryset(self):
                return super().get_queryset().filter(team__members=self.request.user)

    Only declared names work: a URL that sorts or filters on anything else is an invalid value,
    which the page reports (``ui.errors``) and otherwise ignores, keeping the rest of the URL.

    The template reads:

    * ``object_list`` (and ``context_object_name``, if set): the rows of this page.
    * ``page_obj``: ``number``, ``num_pages``, ``count``, ``start_index``, ``end_index``,
      ``previous_url``, ``next_url`` and ``pages``; ``is_paginated``.
    * ``ui``: ``title``, ``columns``, ``rows``, ``search``, ``filters``, ``errors``,
      ``create_url``, for the default template. ``columns`` and ``rows`` are built when
      ``list_display`` is set or the default template is used.

    The rows are queried while rendering, so every render shows the current data.
    """

    exposure_policy = "explicit"
    template_name = "djust/generic/list.html"

    model: Optional[Type[_ModelT]] = None
    queryset: Optional["models.QuerySet[_ModelT]"] = None
    context_object_name: Optional[str] = None

    #: Columns: field names, ``relation__field`` paths, model attributes or ``"__str__"``.
    list_display: Sequence[str] = ()
    #: Text fields the search box looks in. Every word must match one of them.
    search_fields: Sequence[str] = ()
    #: Fields offered as filters: a field with choices, a boolean, or a relation (whose
    #: options are the records the list's own rows refer to).
    filter_fields: Sequence[str] = ()
    #: A Django form for any other filter. Each field's name is the lookup it applies
    #: (``created__gte``); override ``filter_queryset()`` for anything else.
    filter_form_class: Optional[Type[forms.Form]] = None
    #: Fields the list can be sorted by; ``None`` means every column that is a database field.
    sort_fields: Optional[Sequence[str]] = None
    #: The order when the URL names none, as Django's ``ordering``.
    ordering: Union[str, Sequence[str], None] = None
    #: Rows per page; ``None`` shows every row.
    paginate_by: Optional[int] = 25

    #: Where a row links: a URL name (reversed with the row's pk). Default: ``get_absolute_url()``.
    object_url: Optional[str] = None
    #: The "add" link: a URL name or path.
    create_url: Optional[str] = None

    #: The URL's parameter names.
    search_param = "q"
    sort_param = "sort"
    page_param = "page"

    _djust_generic_keys = frozenset({"ui", "object_list", "page_obj", "is_paginated"})
    _djust_injects_context = _djust_generic_keys

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for option in ("list_display", "search_fields", "filter_fields", "sort_fields"):
            if isinstance(getattr(cls, option), str):
                raise ImproperlyConfigured(
                    "%s.%s must be a list of names, not a string." % (cls.__name__, option)
                )
        if getattr(cls, "params_form", None) is not None:
            raise ImproperlyConfigured(
                "%s: LiveListView reads the URL itself. Declare extra filters with "
                "filter_form_class instead of params_form." % cls.__name__
            )

    # -- hooks -------------------------------------------------------------------------

    def get_queryset(self) -> "models.QuerySet[_ModelT]":
        """The rows this person may see, before search and filters. Scope it here."""
        return configured_queryset(self)

    def get_ordering(self) -> Union[str, Sequence[str], None]:
        """The order when the URL names none."""
        return self.ordering

    def search_queryset(
        self, queryset: "models.QuerySet[_ModelT]", query: str
    ) -> "models.QuerySet[_ModelT]":
        """The rows of ``queryset`` where every word of ``query`` is in one of ``search_fields``."""
        paths = list(self.search_fields)
        many = False
        for path in paths:
            hops = _check_declared(self, "search_fields", queryset.model, path, column=True)
            many = many or any(field.many_to_many or field.one_to_many for _m, field in hops)
        for word in list(dict.fromkeys(query.split()))[:_MAX_SEARCH_WORDS]:
            matches = functools.reduce(
                operator.or_, (models.Q(**{"%s__icontains" % path: word}) for path in paths)
            )
            if many:
                # A subquery per word: a join to many rows would repeat a record once per
                # match, and one join per word would multiply those repeats together.
                rows = queryset.model._base_manager.using(queryset._db).filter(matches)
                matches = models.Q(pk__in=rows.order_by().values("pk"))
            queryset = queryset.filter(matches)
        return queryset

    def filter_queryset(
        self, queryset: "models.QuerySet[_ModelT]", filters: Mapping[str, Any]
    ) -> "models.QuerySet[_ModelT]":
        """The rows of ``queryset`` matching ``filters``: ``{field name: cleaned value}``, with
        the filters nobody set left out."""
        for name, value in filters.items():
            _check_lookup(self, queryset.model, name)
            queryset = queryset.filter(**{name: value})
        return queryset

    def get_object_url(self, obj: _ModelT) -> Optional[str]:
        """Where the row for ``obj`` links, or ``None``."""
        return _object_url(self.object_url, obj)

    def get_title(self) -> str:
        return str(self.title or capfirst(self.get_queryset().model._meta.verbose_name_plural))

    # -- the URL -----------------------------------------------------------------------

    def handle_params(self, params: Dict[str, Any], uri: str) -> None:
        """Keep the URL's parameters; every render reads the list's state from them.

        A subclass that overrides this must call ``super().handle_params(params, uri)``.
        """
        given: Mapping[str, Any] = params if isinstance(params, Mapping) else {}
        refused = _form_data_bounds.refusal(None, given)
        if refused is not None:
            _form_data_bounds.warn(self, refused)
            given = {}
        given = _encodable(given)
        if (given.get(self.search_param) or "") != (self._params().get(self.search_param) or ""):
            # Back, Forward or a link changed the search. The browser keeps the text of the box
            # that has the focus, so the box is replaced (see ``_search_context``).
            self._generic_search_box = getattr(self, "_generic_search_box", 0) + 1
        self._generic_params: Dict[str, Any] = given
        try:
            self._generic_path = urlsplit(uri).path if isinstance(uri, str) else ""
        except ValueError:  # the client sends it, and "http://[" is no URL
            self._generic_path = ""

    def _params(self) -> Dict[str, Any]:
        return dict(getattr(self, "_generic_params", None) or {})

    def list_url(self, **changes: Any) -> str:
        """The query string of this list with ``changes`` applied (``None`` removes a parameter)."""
        params = {**self._params(), **changes}
        return "?" + urlencode(
            {name: value for name, value in params.items() if value not in (None, "", [])},
            doseq=True,
        )

    def _patch(self, changes: Mapping[str, Any], *, replace: bool = False) -> None:
        """Move the list, and the browser's URL, to the current parameters plus ``changes``."""
        params = {
            name: value
            for name, value in {
                **self._params(),
                self.page_param: None,
                **_encodable(changes),
            }.items()
            if value not in (None, "", [])
        }
        self._generic_params = params
        if any(isinstance(value, (list, tuple)) for value in params.values()):
            # ``live_patch(params=...)`` writes one value per name; a repeated name goes in the path.
            from djust._internal.state.automatic_state import note_patched_url

            path = getattr(self, "_generic_path", "") or self.request.path
            self.live_patch(path="%s?%s" % (path, urlencode(params, doseq=True)), replace=replace)
            note_patched_url(self, params)
        else:
            self.live_patch(params=params, replace=replace)

    @event_handler
    def set_search(self, value: str = "", **kwargs: Any) -> None:
        """Search for ``value`` from page 1 (``dj-input="set_search"``).

        The URL is replaced, not pushed, so Back does not step through each keystroke.
        """
        self._patch({self.search_param: value}, replace=True)

    @event_handler
    def apply_filters(self, **params: Any) -> None:
        """Apply a submitted search and filter form (``dj-submit="apply_filters"``)."""
        names = {self.search_param, *self._url_form({}).fields}
        names -= {self.page_param, self.sort_param}
        self._patch({name: value for name, value in params.items() if name in names})

    # -- the declared parameters -------------------------------------------------------

    def _columns(self) -> List[str]:
        if self.list_display:
            return list(self.list_display)
        return [_STR] if self.template_name == LiveListView.template_name else []

    def _sortable(self, model: Type[models.Model]) -> List[str]:
        if self.sort_fields is not None:
            names = list(self.sort_fields)
            for name in names:
                hops = _check_declared(self, "sort_fields", model, name, column=True)
                related = getattr(hops[-1][1], "related_model", None)
                if related is not None and _order_discloses(related):
                    raise ImproperlyConfigured(
                        "%s.sort_fields names %r, whose model is ordered by a sensitive field."
                        % (type(self).__name__, name)
                    )
            return names
        sortable = []
        for name in self.list_display:
            if name == _STR:
                continue
            hops = _check_declared(self, "list_display", model, name, column=False)
            # A column on this side of every join: sorting across one would repeat rows.
            if all(f is not None and f.concrete and not f.many_to_many for _m, f in hops):
                related = getattr(hops[-1][1], "related_model", None)
                if related is None or not _order_discloses(related):
                    sortable.append(name)
        return sortable

    def get_filter_field(self, name: str) -> forms.Field:
        """The form field for one of ``filter_fields``."""
        queryset = self.get_queryset()
        field = _check_declared(self, "filter_fields", queryset.model, name, column=True)[-1][1]
        label = _field_label(queryset.model, name)
        if getattr(field, "choices", None):
            choices = [
                (value, text) for value, text in field.flatchoices if value not in (None, "")
            ]
            return forms.TypedChoiceField(
                choices=[("", _ALL_LABEL), *choices],
                coerce=field.to_python,
                empty_value=None,
                required=False,
                label=label,
            )
        if isinstance(field, models.BooleanField):
            return forms.TypedChoiceField(
                choices=[("", _ALL_LABEL), ("true", "Yes"), ("false", "No")],
                coerce=lambda value: value == "true",
                empty_value=None,
                required=False,
                label=label,
            )
        if field.is_relation and field.related_model is not None:
            # Only records these rows refer to: the full table could name people or
            # customers this person has no access to.
            used = queryset.order_by().values("%s__pk" % name)
            return forms.ModelChoiceField(
                queryset=field.related_model._default_manager.filter(pk__in=used),
                empty_label=_ALL_LABEL,
                required=False,
                label=label,
            )
        raise ImproperlyConfigured(
            "%s.filter_fields names %r, which has no choices to offer. Use filter_form_class "
            "with a form field named after the lookup, such as %r."
            % (type(self).__name__, name, "%s__gte" % name)
        )

    def _filter_names(self) -> List[str]:
        declared = list(getattr(self.filter_form_class, "base_fields", None) or ())
        return declared + [name for name in self.filter_fields if name not in declared]

    def _url_form(self, params: Mapping[str, Any]) -> forms.Form:
        """The form that validates the URL: the filters, plus search, sort and page."""
        form = (self.filter_form_class or forms.Form)(data=_bindable(params))
        for name in self.filter_fields:
            form.fields[name] = self.get_filter_field(name)
        own: Dict[str, forms.Field] = {
            self.page_param: forms.IntegerField(min_value=1, required=False, initial=1)
        }
        if self.search_fields:
            own[self.search_param] = forms.CharField(
                max_length=_MAX_SEARCH_LENGTH, required=False, initial=""
            )
        sortable = self._sortable(self.get_queryset().model)
        if sortable:
            own[self.sort_param] = forms.ChoiceField(
                choices=[(s + name, s + name) for name in sortable for s in ("", "-")],
                required=False,
                initial="",
            )
        for name, field in own.items():
            if name in form.fields:
                raise ImproperlyConfigured(
                    "%s has a filter named %r, which is also the URL's own parameter. Rename "
                    "the parameter with search_param, sort_param or page_param."
                    % (type(self).__name__, name)
                )
            form.fields[name] = field
        return form

    def _read_url(self) -> Tuple[forms.Form, Dict[str, Any], Dict[str, List[str]]]:
        """The bound form, its values (a refused parameter takes its default) and its errors."""
        form = self._url_form(self._params())
        if form.is_valid():
            return form, _cleaned_values(form), {}
        return form, fallback_values(form, "fields", self), _error_messages(form)

    # -- rendering ---------------------------------------------------------------------

    def _ordered(self, queryset: "models.QuerySet[_ModelT]", sort: str) -> Any:
        """``queryset`` in the requested order, with the pk last so that pages never overlap."""
        ordering: Any = sort or self.get_ordering()
        if not ordering:
            ordering = queryset.query.order_by or (
                queryset.model._meta.ordering if queryset.query.default_ordering else ()
            )
            if queryset.query.extra_order_by:
                return queryset
        if isinstance(ordering, str):
            ordering = (ordering,)
        if {"pk", "-pk", "?"}.isdisjoint(o for o in ordering if isinstance(o, str)):
            ordering = (*ordering, "pk")
        return queryset.order_by(*ordering)

    def _generic_context(self) -> Dict[str, Any]:
        form, values, errors = self._read_url()
        rows = self.get_queryset()
        filters = {}
        for name in self._filter_names():
            value = values.get(name)
            unset = value in form.fields[name].empty_values or (
                isinstance(value, models.QuerySet) and not value
            )
            if isinstance(form.fields[name], forms.BooleanField):
                unset = not value  # an unticked box filters nothing
            if not unset:
                filters[name] = value
        rows = self.filter_queryset(rows, filters)
        query = values.get(self.search_param) or ""
        if query:
            rows = self.search_queryset(rows, query)
        sort = values.get(self.sort_param) or ""
        rows = self._ordered(rows, sort)

        columns = self._columns()
        relations = self._column_relations(rows.model, columns)
        if relations and not rows.query.deferred_loading[0]:
            rows = rows.select_related(*relations)

        page: Optional[Page] = None
        if self.paginate_by:
            page = Paginator(rows, self.paginate_by).get_page(values.get(self.page_param) or 1)
            rows = page.object_list
        context: Dict[str, Any] = {
            "object_list": rows,
            "page_obj": self._page_context(page) if page is not None else None,
            "is_paginated": page is not None and page.has_other_pages(),
            "ui": {
                **self.get_ui(),
                "columns": self._column_context(rows.model, columns, sort),
                "rows": [
                    {
                        "pk": str(obj.pk),
                        "url": self.get_object_url(obj),
                        "cells": [self.get_cell(obj, name) for name in columns],
                    }
                    for obj in (rows if columns else ())
                ],
                "search": self._search_context(query) if self.search_fields else None,
                "sort": {"name": self.sort_param, "value": sort} if sort else None,
                "filters": self._filter_context(form, errors),
                "is_filtered": bool(query or filters),
                "clear_url": getattr(self, "_generic_path", "") or "?",
                "errors": [
                    {"name": name, "message": " ".join(messages)}
                    for name, messages in errors.items()
                ],
            },
        }
        if self.context_object_name:
            context[self.context_object_name] = rows
        return context

    def get_ui(self) -> Dict[str, Any]:
        return {
            **super().get_ui(),
            "create_url": resolve_url(self.create_url) if self.create_url else None,
        }

    def _column_relations(self, model: Type[models.Model], columns: Iterable[str]) -> List[str]:
        """The to-one relations the columns read, to load with the rows."""
        relations = []
        for path in columns:
            if path == _STR:
                continue
            hops = _check_declared(self, "list_display", model, path, column=False)
            names = []
            for _owner, field in hops:
                if field is None or not (field.many_to_one or field.one_to_one):
                    break
                names.append(field.name)  # not the declared part, which may be "owner_id"
            if names:
                relations.append("__".join(names))
        return relations

    def _column_context(
        self, model: Type[models.Model], columns: Iterable[str], sort: str
    ) -> List[Dict[str, Any]]:
        sortable = set(self._sortable(model))
        context = []
        for name in columns:
            direction = {name: "ascending", "-" + name: "descending"}.get(sort, "")
            target = "-" + name if direction == "ascending" else name
            context.append(
                {
                    "name": name,
                    "label": _field_label(model, name),
                    "direction": direction,
                    # ``dj-patch`` merges into the URL, so page 1 is stated, not left out.
                    "sort_url": (
                        self.list_url(**{self.sort_param: target, self.page_param: 1})
                        if name in sortable
                        else None
                    ),
                }
            )
        return context

    def _search_context(self, query: str) -> Dict[str, Any]:
        return {
            "name": self.search_param,
            "value": query,
            "max_length": _MAX_SEARCH_LENGTH,
            "key": "search-%s" % getattr(self, "_generic_search_box", 0),
        }

    def _filter_context(self, form: forms.Form, errors: Mapping[str, Any]) -> List[Dict[str, Any]]:
        context = []
        for name in self._filter_names():
            field, bound = form.fields[name], form[name]
            value = None if name in errors else bound.value()
            if value in (None, "", []):
                value = field.prepare_value(bound.initial)
            chosen = [str(v) for v in (value if isinstance(value, (list, tuple)) else [value])]
            options: Optional[List[Tuple[Any, Any]]] = None
            multiple = bool(getattr(field.widget, "allow_multiple_selected", False))
            if isinstance(field, forms.BooleanField):
                options, chosen = [("", _ALL_LABEL), ("on", "Yes")], ["on"] if value else [""]
            elif hasattr(field, "choices"):
                options = [(str(v), str(text)) for v, text in _flat(field.choices)]
            context.append(
                {
                    "name": name,
                    "label": str(bound.label),
                    "multiple": multiple,
                    "type": getattr(field.widget, "input_type", None) or "text",
                    "value": "" if value is None else str(value),
                    "options": (
                        None
                        if options is None
                        else [
                            {"value": v, "label": text, "selected": v in chosen}
                            for v, text in options
                        ]
                    ),
                    # ``{value}`` is what the client replaces with the control's value.
                    "patch": "?%s={value}&%s=1" % (name, self.page_param),
                }
            )
        return context

    def _page_context(self, page: Page) -> Dict[str, Any]:
        def url(number: int) -> str:
            return self.list_url(**{self.page_param: number})

        paginator = page.paginator
        return {
            "number": page.number,
            "num_pages": paginator.num_pages,
            "count": paginator.count,
            "start_index": page.start_index(),
            "end_index": page.end_index(),
            "previous_url": url(page.previous_page_number()) if page.has_previous() else None,
            "next_url": url(page.next_page_number()) if page.has_next() else None,
            "pages": [
                {
                    "label": str(number),
                    "url": url(number) if isinstance(number, int) else None,
                    "current": number == page.number,
                }
                for number in paginator.get_elided_page_range(page.number)
            ],
        }


def _flat(choices: Iterable[Any]) -> Iterable[Tuple[Any, Any]]:
    """``choices`` with its option groups opened."""
    for value, text in choices:
        if isinstance(text, (list, tuple)):
            yield from text
        else:
            yield value, text


def _object_url(target: Optional[str], obj: Any) -> Optional[str]:
    """``target`` (a URL name) reversed with ``obj``'s pk, else ``obj.get_absolute_url()``."""
    if target:
        return str(resolve_url(target, obj.pk))
    absolute = getattr(obj, "get_absolute_url", None)
    return str(absolute()) if callable(absolute) else None


# -- detail ----------------------------------------------------------------------------


class LiveDetailView(_GenericViewMixin, SingleObjectMixin[_ModelT], LiveView):
    """One record, selected by the route's ``pk`` or ``slug``.

    The record is looked up in ``get_queryset()`` and authorized with
    ``has_object_permission()`` before the first render and again before every event, as
    ``ModelFormMixin`` does, so ``self.object`` in a handler is the current record and one this
    person may still use::

        class ProjectDetail(LiveDetailView):
            model = Project
            display_fields = ["name", "status"]

            @event_handler
            def archive(self):
                self.object.archive()

    A record that is missing or out of reach is a 403, the same for both.

    The template reads ``object`` (and ``context_object_name``, if set) and ``ui``: ``title``,
    ``fields``, ``edit_url``, ``list_url``.
    """

    exposure_policy = "explicit"
    template_name = "djust/generic/detail.html"

    #: What the default template shows, named as in ``LiveListView.list_display``.
    display_fields: Sequence[str] = ()
    #: The edit link: a URL name, reversed with the record's pk.
    edit_url: Optional[str] = None
    #: The link back to the list: a URL name or path.
    list_url: Optional[str] = None

    def get_title(self) -> str:
        return str(self.title or self.object or "")

    def get_ui(self) -> Dict[str, Any]:
        obj = self.object
        fields = []
        for name in self.display_fields if obj is not None else ():
            model = type(obj)
            if name != _STR:
                _check_declared(self, "display_fields", model, name, column=False)
            fields.append({"label": _field_label(model, name), "value": self.get_cell(obj, name)})
        pk = obj.pk if obj is not None else None
        return {
            **super().get_ui(),
            "fields": fields,
            "edit_url": resolve_url(self.edit_url, pk)
            if self.edit_url and pk is not None
            else None,
            "list_url": resolve_url(self.list_url) if self.list_url else None,
        }


# -- forms -----------------------------------------------------------------------------


class _FormPageMixin(_GenericViewMixin):
    """What the three form views share: the page around the form, and where it goes next."""

    template_name: Optional[str] = "djust/generic/form.html"

    #: Where a valid form goes: a URL name or path. Without one a saved record's
    #: ``get_absolute_url()`` is used, and without that the page stays and says so.
    success_url: Optional[str] = None
    #: Shown when the page stays.
    saved_message = "Saved."
    submit_label = "Save"
    #: The "Cancel" link: a URL name or path.
    cancel_url: Optional[str] = None

    def get_success_url(self) -> Optional[str]:
        """Where a valid form goes, or ``None`` to stay on the page."""
        if self.success_url:
            return str(resolve_url(self.success_url))
        obj = getattr(self, "object", None)
        return _object_url(None, obj) if obj is not None else None

    def get_ui(self) -> Dict[str, Any]:
        return {
            **super().get_ui(),
            "submit_label": str(self.submit_label),
            "cancel_url": resolve_url(self.cancel_url) if self.cancel_url else None,
        }

    def _finish(self, *, clear: bool) -> None:
        """Leave for ``get_success_url()``, or stay with ``saved_message``."""
        url = self.get_success_url()
        if url:
            self.live_redirect(url)  # type: ignore[attr-defined]  # mixin: LiveView provides it
            return
        if clear:
            self.reset_form()  # type: ignore[attr-defined]  # mixin: FormMixin provides it
        self.success_message = str(self.saved_message)


@functools.lru_cache(maxsize=256)
def _model_form(model: Type[models.Model], fields: Union[str, Tuple[str, ...]]) -> Any:
    return forms.modelform_factory(model, fields=fields)


class _ModelFormPageMixin(_FormPageMixin):
    """A form page for one model: ``form_class``, or ``model`` and ``fields``."""

    model: Any = None
    #: The editable fields, when there is no ``form_class``. Name them: a field left out
    #: here cannot be written by a person who adds it to the request.
    fields: Union[str, Sequence[str], None] = None

    def get_form_class(self) -> Any:
        """``form_class``, or a ``ModelForm`` of ``model`` with ``fields``."""
        form_class = getattr(self, "form_class", None)
        if form_class is not None:
            return form_class
        model = self.model
        if model is None and getattr(self, "queryset", None) is not None:
            model = self.queryset.model  # type: ignore[attr-defined]
        if model is None or self.fields is None:
            raise ImproperlyConfigured(
                "%s needs form_class, or model and fields." % type(self).__name__
            )
        return _model_form(
            model, self.fields if isinstance(self.fields, str) else tuple(self.fields)
        )

    def _title_for(self, verb: str) -> str:
        model = self.get_form_class()._meta.model
        return "%s %s" % (verb, model._meta.verbose_name)


class LiveFormView(_FormPageMixin, FormMixin, LiveView):
    """A page around a Django form, validated as it is filled in.

    Set ``form_class`` and say what a valid form does::

        class ContactView(LiveFormView):
            title = "Contact us"
            form_class = ContactForm
            success_url = "contact-thanks"

            def form_valid(self, form):
                send_message(form.cleaned_data)
                super().form_valid(form)      # goes to success_url

    Nothing is saved here, as in Django's ``FormView``; ``LiveCreateView`` and
    ``LiveUpdateView`` save a ``ModelForm``. The template reads what ``FormMixin`` provides
    and ``ui``: ``title``, ``submit_label``, ``cancel_url``.
    """

    exposure_policy = "explicit"

    def form_valid(self, form: forms.Form) -> None:
        """Go to ``success_url``, or clear the form and say it was received."""
        self._finish(clear=True)


class LiveCreateView(_ModelFormPageMixin, FormMixin, LiveView):
    """Create a record from ``form_class``, or from ``model`` and ``fields``.

    To set what the form does not offer, such as an owner, do it before the save::

        def form_valid(self, form):
            form.instance.owner = self.request.user
            super().form_valid(form)

    ``self.object`` is the new record once ``form_valid()`` has saved it.
    """

    exposure_policy = "explicit"

    @property
    def object(self) -> Any:
        """The record this event created, or ``None``."""
        return self.__dict__.get("_generic_object")

    def get_title(self) -> str:
        return str(self.title or self._title_for("New"))

    def form_valid(self, form: forms.ModelForm) -> None:
        """Save the record and go to ``get_success_url()``."""
        self._generic_object = form.save()
        self._finish(clear=True)


class LiveUpdateView(_ModelFormPageMixin, ModelFormMixin[_ModelT], LiveView):
    """Edit the record the route selects, from ``form_class`` or ``model`` and ``fields``.

    The record is looked up and authorized as ``ModelFormMixin`` describes: again before every
    event, never from client data. Scope ``get_queryset()`` or define
    ``has_object_permission()``; the check ``djust.S013`` reports a view with neither.
    """

    exposure_policy = "explicit"

    def get_title(self) -> str:
        return str(self.title or self._title_for("Edit"))

    def form_valid(self, form: forms.ModelForm) -> None:
        """Save the record and go to ``get_success_url()``."""
        self.object = form.save()
        self._finish(clear=False)
