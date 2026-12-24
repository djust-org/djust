"""
Admin-specific form handling for djust admin_ext.

Extends djust's FormMixin with ModelAdmin integration for FK/M2M fields,
readonly fields, and fieldset-based rendering.
"""

import logging
from typing import Any, Dict, FrozenSet, Iterable, List, Optional

from django import forms
from django.http import Http404
from django.db.models import ForeignKey, ManyToManyField, OneToOneField
from django.db.models.fields import DateField, DateTimeField, TimeField
from djust.admin_ext.adapters import picker_value
from djust.decorators import event_handler
from djust.forms import FormMixin

logger = logging.getLogger(__name__)

#: How many related rows a foreign-key or many-to-many select offers besides the current ones.
MAX_RELATED_OPTIONS = 100


class AdminFormMixin(FormMixin):
    """
    FormMixin extended for ModelAdmin integration.

    Provides:
    - Form creation via ModelAdmin.get_form()
    - FK/M2M field option loading
    - Date/DateTime/Time field detection
    - Readonly field support
    - Fieldset-based rendering

    Usage:
        class ModelDetailView(AdminBaseMixin, AdminFormMixin, LiveView):
            template_name = "djust_admin/model_detail.html"

            def form_valid(self, form):
                self.object = form.save()
                self.save_success = True
    """

    # Set by subclass or during mount()
    object: Optional[Any] = None

    # Provided by the co-mixed ``AdminBaseMixin`` / ``LiveView`` collaborators
    # (e.g. ``ModelDetailView(AdminBaseMixin, AdminFormMixin, LiveView)``).
    # Annotation-only so they document the contract for the strict type-checker
    # without shadowing the runtime attrs/properties from those mixins.
    request: Any
    _model: Any
    _model_admin: Any

    def mount(self, request: Any, object_id: Optional[Any] = None, **kwargs: Any) -> None:
        """Initialize form on view mount with model instance."""
        self.request = request
        self.object_id = object_id

        # Load object if editing
        if object_id and self._model:
            # Through the ModelAdmin's queryset, as Django's change view does:
            # a row get_queryset() leaves out is not found.
            self.object = self._model_admin.get_object(request, object_id)
            if self.object is None:
                raise Http404("No such object.")
        else:
            self.object = None

        # Initialize form state - don't call parent mount() which expects form_class
        self.form_data = {}
        self.form_errors = {}
        self.field_errors = {}
        self.is_valid = False
        self.success_message = ""
        self.error_message = ""

        # Initialize form data: the object's values, or on the add page the form's initial values
        # (the model fields' defaults), as Django's admin shows them. A Save submits what the page
        # shows, so a default left out here would be stored as empty.
        from djust.serialization import form_withheld_field_names

        form = self._create_form()
        # A secret-like floor field (the ``password`` column of a ``User``) is not seeded with its
        # stored value: ``form_data`` reaches ``get_field_value()``, the live renderers and the
        # state the framework reports.
        withheld = form_withheld_field_names(form)
        for field in form:
            self.form_data[field.name] = "" if field.name in withheld else field.value()

        # Create initial form instance
        self.form_instance = self._create_form()

    def _create_form(self, data: Optional[Dict[str, Any]] = None) -> forms.Form:
        """
        Create a form instance using ModelAdmin.get_form().

        Overrides FormMixin._create_form() to use the ModelAdmin's form class
        with proper instance binding.

        Args:
            data: Form data dictionary

        Returns:
            Django Form instance
        """
        from djust.serialization import protect_blanked_floor_columns

        form_class = self._model_admin.get_form(self.request, self.object)

        form = (
            form_class(data=data, instance=self.object)
            if data
            else form_class(instance=self.object)
        )
        # Only what the page lets the person edit is a form field, as in Django's admin: a
        # readonly field is shown from the row, an excluded one and one the ModelAdmin does not
        # show are not on the page, and none of them is bound, validated or saved (#4218).
        editable = self._editable_field_names()
        for name in [n for n in form.fields if n not in editable]:
            del form.fields[name]
        # What is seeded WITHOUT its stored value would be saved as empty by an untouched re-post:
        # a disabled form field keeps its initial value (the same call ``FormMixin.get_form()`` makes).
        protect_blanked_floor_columns(form)
        return form

    def get_field_options(self, field_name: str) -> List[Dict[str, str]]:
        """
        Get FK/M2M options for a field.

        Returns a list of {"value": pk, "label": str(obj)} for related objects: the first
        ``MAX_RELATED_OPTIONS`` the form field accepts, and always the field's current value(s).
        A Save submits the options that are selected on the page, so a current value that is not
        an option would be cleared by a Save that never touched the field.

        Args:
            field_name: Name of the field

        Returns:
            List of option dicts for select rendering
        """
        try:
            django_field = self._model._meta.get_field(field_name)
            if isinstance(django_field, (ForeignKey, OneToOneField, ManyToManyField)):
                form = self.form_instance
                form_field = form.fields.get(field_name) if form is not None else None
                if isinstance(form_field, forms.ModelChoiceField):
                    queryset, key = form_field.queryset, form_field.to_field_name or "pk"
                else:
                    queryset, key = django_field.remote_field.model.objects.all(), "pk"
                options: Dict[str, str] = {}

                def add(objects: Iterable[Any]) -> None:
                    for obj in objects:
                        options.setdefault(str(obj.serializable_value(key)), str(obj))

                add(queryset[:MAX_RELATED_OPTIONS])
                # The stored value(s), even one the form's queryset leaves out: Save then names
                # it as invalid instead of dropping it.
                add(self._stored_related(django_field, options))
                # A value picked on this page. Only from the queryset: it is the client's.
                picked = self.form_data.get(field_name)
                picked = picked if isinstance(picked, (list, tuple)) else [picked]
                missing = [v for v in picked if v not in (None, "") and str(v) not in options]
                if missing:
                    try:
                        add(queryset.filter(**{f"{key}__in": missing}))
                    except (TypeError, ValueError, OverflowError, forms.ValidationError):
                        logger.debug("Not a value of %s", field_name, exc_info=True)
                return [{"value": value, "label": label} for value, label in options.items()]
        except Exception:
            logger.debug("Failed to get field options for %s", field_name, exc_info=True)
        return []

    def _stored_related(self, django_field: Any, known: Dict[str, str]) -> List[Any]:
        """The related objects the row holds now, less a foreign key already in ``known``."""
        if self.object is None or self.object.pk is None:
            return []
        if isinstance(django_field, ManyToManyField):
            return list(getattr(self.object, django_field.name).all())
        stored = getattr(self.object, django_field.attname)
        if stored is None or str(stored) in known:
            return []
        related = getattr(self.object, django_field.name)
        return [] if related is None else [related]

    def get_field_info(self, field_name: str) -> Dict[str, Any]:
        """
        Get field metadata for rendering.

        Returns info about field type (FK, M2M, date, etc.) and options.

        Args:
            field_name: Name of the field

        Returns:
            Dict with field type info and options
        """
        info = {
            "is_foreign_key": False,
            "is_many_to_many": False,
            "is_date": False,
            "is_datetime": False,
            "is_time": False,
            "options": [],
            "input_type": None,  # None = let adapter auto-detect field type
        }

        try:
            django_field = self._model._meta.get_field(field_name)

            if isinstance(django_field, (ForeignKey, OneToOneField)):
                info["is_foreign_key"] = True
                info["options"] = self.get_field_options(field_name)
            elif isinstance(django_field, ManyToManyField):
                info["is_many_to_many"] = True
                info["options"] = self.get_field_options(field_name)
            elif isinstance(django_field, DateTimeField):
                info["is_datetime"] = True
                info["input_type"] = "datetime-local"
            elif isinstance(django_field, DateField):
                info["is_date"] = True
                info["input_type"] = "date"
            elif isinstance(django_field, TimeField):
                info["is_time"] = True
                info["input_type"] = "time"
        except Exception:
            logger.debug("Failed to get field info for %s", field_name, exc_info=True)

        return info

    def get_field_value(self, field_name: str, default: Any = "") -> Any:
        """
        Get current value for a field with FK/M2M and date handling.

        Overrides FormMixin.get_field_value() to properly format FK IDs,
        M2M lists, and date/time values.

        Args:
            field_name: Name of the field
            default: Default value if not found

        Returns:
            Field value, properly formatted
        """
        # Check form_data first
        if field_name in self.form_data:
            return self._without_stored_secret(
                field_name, self.form_data.get(field_name, default), default
            )

        # Get from object if available
        if not self.object:
            return default

        # The fallback reads the column straight off the instance: not a secret-like floor one.
        from djust.serialization import model_field_value_withheld

        if model_field_value_withheld(self._model, field_name):
            return default

        try:
            django_field = self._model._meta.get_field(field_name)

            # ForeignKey - return the ID
            if isinstance(django_field, (ForeignKey, OneToOneField)):
                fk_value = getattr(self.object, f"{field_name}_id", None)
                return str(fk_value) if fk_value is not None else default

            # ManyToMany - return list of IDs
            elif isinstance(django_field, ManyToManyField):
                if self.object.pk:
                    selected_ids = list(
                        getattr(self.object, field_name).values_list("pk", flat=True)
                    )
                    return [str(pk) for pk in selected_ids]
                return []

            # Date/DateTime/Time - format properly
            elif isinstance(django_field, DateTimeField):
                obj_value = getattr(self.object, field_name, None)
                if obj_value:
                    return picker_value(obj_value, "datetime-local")
                return default

            elif isinstance(django_field, DateField):
                obj_value = getattr(self.object, field_name, None)
                if obj_value:
                    return picker_value(obj_value, "date")
                return default

            elif isinstance(django_field, TimeField):
                obj_value = getattr(self.object, field_name, None)
                if obj_value:
                    return picker_value(obj_value, "time")
                return default

            # Regular field
            else:
                return getattr(self.object, field_name, default)

        except Exception:
            logger.debug("Failed to get field value for %s", field_name, exc_info=True)
            return default

    def _without_stored_secret(self, field_name: str, value: Any, default: Any = "") -> Any:
        """``FormMixin``'s read-time guard, with a lost form rebuilt the admin way (``form_class`` is
        unset here, so the base class has no form to rebuild)."""
        if (
            value
            and self._form_instance is None
            and getattr(self, "_model_admin", None) is not None
        ):
            self._form_instance = self._create_form()
        return super()._without_stored_secret(field_name, value, default)

    def _stored_row_expected(self) -> bool:
        """An admin change page names its row by ``object_id`` (the add page has none)."""
        return bool(getattr(self, "object_id", None))

    def _form_class_for_restore(self) -> Any:
        """The ModelAdmin's form class for the object being edited (``form_class`` is unset here)."""
        return self._model_admin.get_form(self.request, self.object)

    def _shown_field_names(self) -> Optional[FrozenSet[str]]:
        """The fields the ModelAdmin puts on the page: its ``fieldsets`` (``fields`` by default).
        None for an admin object that has no fieldsets (no restriction beyond its form)."""
        admin = getattr(self, "_model_admin", None)
        if admin is None or not hasattr(admin, "get_fieldsets"):
            return None
        request, obj = getattr(self, "request", None), getattr(self, "object", None)
        names: set = set()
        for _name, options in admin.get_fieldsets(request, obj):
            for entry in options.get("fields", ()):
                # A tuple is several fields on one line (Django's fieldsets).
                names.update(entry if isinstance(entry, (list, tuple)) else (entry,))
        return frozenset(names)

    def _readonly_or_excluded_names(self) -> FrozenSet[str]:
        """The ModelAdmin's readonly and excluded fields."""
        admin = getattr(self, "_model_admin", None)
        request, obj = getattr(self, "request", None), getattr(self, "object", None)
        names: set = set()
        for hook in ("get_readonly_fields", "get_exclude"):
            of = getattr(admin, hook, None)
            if of is not None:
                names.update(of(request, obj) or ())
        return frozenset(names)

    def _editable_field_names(self) -> FrozenSet[str]:
        """The fields a person edits on this page, the only ones a submission can write (#4218).

        The fields the ModelAdmin shows (``fieldsets`` / ``fields``) that its form class declares,
        less its readonly and excluded fields: Django's admin form. A field a custom
        ``ModelAdmin.form`` declares but the admin does not show is not editable, so a forged
        frame cannot write it. Read from the form CLASS: ``_create_form`` prunes its form to
        this set.
        """
        admin = getattr(self, "_model_admin", None)
        if admin is None:
            return frozenset()
        form_class = admin.get_form(getattr(self, "request", None), getattr(self, "object", None))
        declared = getattr(form_class, "base_fields", {})
        shown = self._shown_field_names()
        withheld = self._readonly_or_excluded_names()
        return frozenset(
            name for name in declared if (shown is None or name in shown) and name not in withheld
        )

    def _declared_field_names(self) -> FrozenSet[str]:
        """The fields of the ModelAdmin form (``form_class`` is unset here), which are not the
        client's to add: they do not count toward ``max_form_fields`` (#3834)."""
        fields = getattr(getattr(self, "form_instance", None), "fields", None)
        return frozenset(fields or ())

    @event_handler(parameter_policy="strict")
    def validate_field(
        self, field: str = "", field_name: str = "", value: Any = None, **kwargs: Any
    ) -> None:
        """
        Validate a single field in real-time.

        Extends FormMixin.validate_field() to work with ModelAdmin forms, and
        carries the same ``field`` / ``field_name`` coalesce — the client sends
        ``field`` (#2137).

        A declared handler, like the one it overrides: an override without
        ``@event_handler`` is not exposed, so on an explicit-exposure view (the
        admin's) every keystroke was refused (#4218). It takes strict parameters
        whatever the project's policy. The admin's fields bind it by name alone
        (``dj-input="validate_field"``), so the client sends the generated
        ``field`` and ``value``: the field's name and its value (a checkbox's
        checked state, a multiple select's list).

        Args:
            field: Name of the field to validate — what the client sends
            field_name: Legacy alias for ``field``
            value: Current field value
        """
        name = field or field_name
        if not name:
            return
        field_name = name

        # Ensure form state is initialized
        if not hasattr(self, "form_data"):
            self.form_data = {}
        if not hasattr(self, "field_errors"):
            self.field_errors = {}

        # Update form data (refused, not stored, past the form-data limits: #3834)
        if self._refuse_form_data({field_name: value}):
            return
        self.form_data[field_name] = value

        # Create form with current data
        form = self._create_form(self.form_data)

        # Clear previous error for this field
        if field_name in self.field_errors:
            del self.field_errors[field_name]

        # Validate the specific field
        if field_name in form.fields:
            # `form_field`, not `field` — `field` is a PARAMETER now (the key
            # the client sends), and rebinding it here shadowed it. See the
            # note in djust/forms.py.
            form_field = form.fields[field_name]
            try:
                cleaned_value = form_field.clean(value)
                form_field.run_validators(cleaned_value)

                # Run form's clean method for this field if it exists
                if not hasattr(form, "cleaned_data"):
                    form.cleaned_data = {}
                form.cleaned_data[field_name] = cleaned_value

                clean_method = getattr(form, f"clean_{field_name}", None)
                if clean_method:
                    clean_method()

            except forms.ValidationError as e:
                from djust.serialization import scrub_error_messages

                self.field_errors[field_name] = scrub_error_messages(form, field_name, e.messages)

        # Update form instance
        self.form_instance = form

    def submit_form(self, **kwargs: Any) -> None:
        """
        Handle form submission.

        Extends FormMixin.submit_form() to work with ModelAdmin forms.
        """
        # Merge kwargs into form_data (refused whole past the form-data limits: #3834)
        if self._refuse_form_data(kwargs):
            return
        self.form_data.update(kwargs)

        # Create form with all data
        form = self._create_form(self.form_data)
        from djust.serialization import keep_withheld_columns_when_blank

        keep_withheld_columns_when_blank(form)

        # Validate entire form
        if form.is_valid():
            self.is_valid = True
            self.field_errors = {}
            self.form_errors = {}
            self.form_instance = form

            # Call form_valid hook
            if hasattr(self, "form_valid"):
                self.form_valid(form)
        else:
            self.is_valid = False
            from djust.serialization import form_errors_without_secret_values

            safe_errors = form_errors_without_secret_values(form)
            self.field_errors = {field: errors for field, errors in safe_errors.items()}

            non_field = safe_errors.get("__all__")
            if non_field:
                self.form_errors = non_field

            if safe_errors is not form.errors:
                form._errors = safe_errors
            self.form_instance = form

            # Call form_invalid hook
            if hasattr(self, "form_invalid"):
                self.form_invalid(form)
