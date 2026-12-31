"""
Multi-step form wizard mixin for djust LiveViews.

WizardMixin manages step navigation, per-step validation, and data collection
for guided multi-step form flows. Compose with LiveView to build wizards:

    class ClaimIntakeView(WizardMixin, LiveView):
        wizard_steps = [
            {"name": "personal", "title": "Personal Info", "form_class": PersonalInfoForm},
            {"name": "details",  "title": "Details",       "form_class": DetailsForm},
            {"name": "review",   "title": "Review"},
        ]

        def on_wizard_complete(self, step_data):
            # step_data["personal"] → dict of raw string values from PersonalInfoForm
            # step_data["details"]  → dict of raw string values from DetailsForm
            MyModel.objects.create(**step_data["personal"])

Template context provided on every render:

    current_step.name       — step identifier
    current_step.title      — human-readable title
    current_step.index      — 0-based index
    total_steps             — total number of steps
    progress_percent        — floor(index / total * 100)
    steps                   — list of step dicts with is_current / is_completed flags
    can_go_back             — True if not on first step
    can_go_forward          — True if current step is already completed
    is_first_step / is_last_step
    form_data               — {field_name: current_value} for current step's form
    form_required           — {field_name: bool} required flag per field
    form_choices            — {field_name: [{value, label}, ...]} for choice fields
    field_html              — {field_name: SafeString} pre-rendered widget HTML with
                              dj-change="validate_field" and data-field bindings
    step_errors             — {field_name: [error_msg, ...]} for current step
    step_data               — all collected data across steps

Event handlers available to templates via dj-click / dj-submit:

    next_step               — merge the fields the step's form posted, validate the
                              current step, advance if valid
    prev_step               — go back one step (no validation)
    go_to_step              — jump to a completed step (dj-value-step-index:int=N)
    update_step_field       — update a single field value (data-field=name)
    validate_field          — bridge for as_live_field() dj-change events: stores the
                              value and validates that one field
    submit_wizard           — merge the last step's posted fields, validate all steps,
                              call on_wizard_complete()

Hooks: get_wizard_steps() returns the steps (``wizard_steps`` by default; override
it for steps that depend on the record, #4011); get_wizard_initial() /
get_wizard_step() resume stored progress at mount, and resume_wizard() applies them
again for a view whose steps are known only after its own load; on_step_saved()
runs when next_step has validated a step.

Implementation notes
--------------------
Several design decisions here work around known djust serialization constraints:

- Public attrs only for step state (wizard_step_index, wizard_step_data, etc.).
  Private (_) attrs are wiped between WebSocket events — they cannot hold state
  that must survive across user interactions.

- _steps property calls get_wizard_steps(), which reads type(self).wizard_steps,
  not self.wizard_steps. djust serializes ALL public instance attributes to JSON,
  including class-level ones. Django form classes are not JSON-serializable, so
  they come back as None after the first event.  Reading from the class
  definition always returns the original value. An override of
  get_wizard_steps() builds the steps from state it keeps (step names, keys)
  and maps them to form classes each time; it never stores the classes.

- Never store form.cleaned_data in wizard_step_data. Django's cleaned_data
  contains Python objects (datetime.date, Decimal, etc.) that are not JSON-
  serializable. Store the original string inputs; parse in on_wizard_complete().
"""

import logging
import math
from collections.abc import Mapping
from typing import Any, ClassVar, Dict, Optional, Union

from django.core.exceptions import ValidationError

from djust._internal.transport import form_data_bounds as _form_data_bounds
from djust._internal.exposure.core import ProviderContract
from djust._internal.exposure.providers import provide_context_items
from .decorators import event_handler
from .forms import initial_field_value

logger = logging.getLogger(__name__)


def _submittable(field: Any, value: Any) -> Any:
    """``value`` as the text its widget shows, unless it is already JSON-plain.

    ``wizard_step_data`` holds what the browser would submit and is public,
    JSON-serialised state, so a drawn ``datetime`` is stored as the widget's
    text (which the field parses back), never as the object. A multi-value
    widget (``SelectMultiple``, ``CheckboxSelectMultiple``) shows a list, and
    the browser submits one value per item, so a list stays a list.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    shown = field.widget.format_value(value)
    if isinstance(shown, (list, tuple)):
        return [str(item) for item in shown]
    return str(value) if shown is None else str(shown)


#: ADR-038 E2-1: the wizard's render-only context keys. The flat
#: ``<field>_choices`` aliases depend on each step's runtime form fields, so
#: they cannot be declared here; ``get_context_data`` adds them as plain
#: context entries (#4177).
WIZARD_PROVIDER = ProviderContract(
    "djust.wizard",
    rendered=frozenset(
        {
            "current_step",
            "total_steps",
            "progress_percent",
            "steps",
            "can_go_back",
            "can_go_forward",
            "is_first_step",
            "is_last_step",
            "form_data",
            "form_choices",
            "form_required",
            "field_html",
            "step_data",
            "step_errors",
        }
    ),
    tracked=frozenset(
        {
            "wizard_step_index",
            "wizard_step_data",
            "wizard_step_errors",
            "wizard_completed_steps",
        }
    ),
)


class WizardMixin:
    """Multi-step form wizard mixin for djust LiveViews.

    Place **before** LiveView in the MRO so wizard methods are found first::

        class MyWizard(WizardMixin, LiveView):
            wizard_steps = [...]

    See module docstring for full usage and implementation notes.
    """

    wizard_steps: list = []  # Subclasses override with a list of step dicts
    _djust_context_providers = (WIZARD_PROVIDER,)

    #: DOM event that triggers `validate_field` on **text-stream widgets**
    #: (``TextInput``, ``Textarea``, ``NumberInput``, ``EmailInput``,
    #: ``URLInput``, ``PasswordInput``). Default ``"dj-change"`` fires on
    #: blur. Set to ``"dj-input"`` to fire on every keystroke (debounced
    #: client-side) — required when fields can be pre-filled and submitted
    #: without an intermediate blur (#1095).
    #:
    #: Click-fired widgets (``RadioSelect``, ``CheckboxInput``,
    #: ``CheckboxSelectMultiple``, ``Select``) always use ``"dj-change"``
    #: regardless of this setting — they commit exactly one value per user
    #: interaction, so there's no event stream to batch. This scoping keeps
    #: ``wizard_input_event = "dj-input"`` doing what #1095 intends (capture
    #: unblurred text edits) without accidentally also applying dj-input
    #: semantics to widgets that don't have a text stream.
    wizard_input_event: str = "dj-change"

    #: Optional opt-in to skip ``field_html`` rendering for fields not in this
    #: collection. Default ``None`` renders ALL fields in the current step's
    #: form (pre-#1097 behavior). Set to any iterable of field names (list,
    #: tuple, set, frozenset — anything that supports ``in`` membership) to
    #: render only those — useful when a step's form has many fields but the
    #: template only references a subset (e.g. conditional owner-info fields
    #: hidden behind ``is_vehicle_owner == "no"``). Per-step overrides via
    #: the step dict's ``"rendered_fields"`` key — explicit ``None`` at the
    #: step level reverts that step to render-all. Excluded field names
    #: produce no ``field_html[fname]`` entry; templates that reference them
    #: via ``{{ field_html.unused|safe }}`` render empty (intentional — the
    #: opt-out is a contract between view and template). Closes #1097.
    wizard_rendered_fields = None

    @property
    def _steps(self) -> list:
        """The wizard's steps: what :meth:`get_wizard_steps` returns."""
        return self.get_wizard_steps()

    def get_wizard_steps(self) -> list:
        """The step dicts of this wizard. The default is the class's ``wizard_steps``.

        Read from the CLASS definition, not the instance: djust serializes all
        public instance attributes to JSON between events, and the form classes
        in ``wizard_steps`` are not JSON-serializable.

        Override it for steps that depend on the instance, such as the record
        being edited (#4011): build the list from state the view keeps (step
        names or keys, public or private) and map them to form classes, for
        example through a module-level dict. It is called many times per event,
        so keep it cheap, and it must return the same steps (the same form
        classes, in the same order) each time for the same state. Never store
        the form classes on the instance. A view whose steps are known only
        after its own ``mount()`` has loaded something calls
        :meth:`resume_wizard` at the end of that ``mount()``.
        """
        return type(self).wizard_steps

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def mount(self, request: Any, **kwargs: Any) -> None:
        """Initialise wizard state on first load.

        The wizard starts at the step ``get_wizard_step()`` names, with the
        answers ``get_wizard_initial()`` returns; both default to "the first
        step, nothing answered", so a wizard that overrides neither behaves as
        before (#3965).
        """
        # WizardMixin is mixed into a LiveView subclass at runtime; the MRO
        # supplies mount()/get_context_data(). mypy only sees object here.
        super().mount(request, **kwargs)  # type: ignore[misc]
        self.wizard_step_index: int = 0
        self.wizard_step_data: dict[str, dict[str, Any]] = {}
        self.wizard_step_errors: dict[str, dict[str, list]] = {}
        self.wizard_completed_steps: list[int] = []
        self._resume_wizard()

    # ------------------------------------------------------------------
    # Resuming stored progress (#3965)
    # ------------------------------------------------------------------

    def get_wizard_initial(self) -> Dict[str, Dict[str, Any]]:
        """The answers a wizard starts with: ``{step_name: {field_name: value}}``.

        Called by ``mount()`` (``self.request`` is set), and again by
        :meth:`resume_wizard` when a view calls it. Override it to resume
        a wizard from stored progress, e.g. rows an application form saved as
        the person went. The default returns ``{}``: nothing answered.

        A value may be what the field's widget shows or a Python object the
        field accepts (a ``date``, a model instance for a choice field): it is
        stored as the text the browser would submit, because
        ``wizard_step_data`` is public, JSON-serialised state. A step the
        wizard does not declare, a step without a form, and a name the step's
        form does not have are ignored (logged at warning level).
        """
        return {}

    def get_wizard_step(self) -> Union[int, str]:
        """The step a wizard starts at: its index, or its ``"name"``.

        Called by ``mount()`` after ``get_wizard_initial()``. The default is
        ``0``. Override it to open at the first step the person has not
        finished. A step that does not exist (an index out of range, an
        unknown name) starts at ``0``, with a warning in the log. Every step
        before the one named counts as completed, so ``go_to_step`` can return
        to it; ``next_step`` still validates the step it advances from, and
        ``submit_wizard`` validates all of them again.
        """
        return 0

    def resume_wizard(self) -> None:
        """Apply ``get_wizard_initial()`` / ``get_wizard_step()`` to the fresh state.

        ``WizardMixin.mount()`` calls it, and does nothing here when the wizard
        has no steps yet. A view whose steps come from a record it loads in its
        own ``mount()`` after ``super().mount()`` (an override of
        :meth:`get_wizard_steps`, #4011) calls it again at the end of that
        ``mount()``, once the steps are known. Call it from ``mount()`` only: it
        replaces the answers and the current step, so calling it later throws
        away what the person has entered.

        Never a client event, even when an override carries ``@event_handler``:
        a browser must not be able to reset the wizard
        (``websocket_utils._check_event_security``).
        """
        self._resume_wizard()

    resume_wizard._djust_server_only = True  # type: ignore[attr-defined]

    def _resume_wizard(self) -> None:
        """The implementation of :meth:`resume_wizard` (what ``mount()`` calls)."""
        steps = self._steps
        if not steps:
            return
        initial = self.get_wizard_initial()
        if initial:
            self.wizard_step_data = self._wizard_initial_data(steps, initial)
        wanted = self.get_wizard_step()
        index = self._wizard_step_index_for(steps, wanted)
        if index is None:
            logger.warning(
                "%s.get_wizard_step() returned %r, which is not a step of the wizard "
                "(%d steps); starting at the first step",
                type(self).__name__,
                wanted,
                len(steps),
            )
            index = 0
        self.wizard_step_index = index
        self.wizard_completed_steps = list(range(index))

    @staticmethod
    def _wizard_step_index_for(steps: list, wanted: Any) -> Optional[int]:
        """The index of the step *wanted* names (an index or a name), or ``None``."""
        if isinstance(wanted, bool):
            return None
        if isinstance(wanted, int):
            return wanted if 0 <= wanted < len(steps) else None
        if isinstance(wanted, str):
            for position, step in enumerate(steps):
                if step.get("name") == wanted:
                    return position
        return None

    def _wizard_initial_data(
        self, steps: list, initial: Mapping[str, Any]
    ) -> Dict[str, Dict[str, Any]]:
        """*initial* as ``wizard_step_data``: declared form steps and fields only, JSON-plain."""
        by_name = {step.get("name"): step for step in steps}
        data: Dict[str, Dict[str, Any]] = {}
        for step_name, answers in initial.items():
            step = by_name.get(step_name)
            form_class = step.get("form_class") if step else None
            if form_class is None or not isinstance(answers, Mapping):
                logger.warning(
                    "%s.get_wizard_initial() has answers for %r, which is not a step "
                    "with a form; ignored",
                    type(self).__name__,
                    step_name,
                )
                continue
            fields = form_class().fields
            kept: Dict[str, Any] = {}
            for field_name, value in answers.items():
                field = fields.get(field_name)
                if field is None:
                    logger.warning(
                        "%s.get_wizard_initial() has a value for %r, which the form of "
                        "step %r does not have; ignored",
                        type(self).__name__,
                        field_name,
                        step_name,
                    )
                    continue
                kept[field_name] = _submittable(field, field.prepare_value(value))
            data[step_name] = kept
        return data

    # ------------------------------------------------------------------
    # Callable initials (#3063)
    # ------------------------------------------------------------------

    def _pin_callable_initials(self) -> None:
        """Draw the current step's callable field initials once and keep them.

        A field such as ``UUIDField(initial=uuid.uuid4)`` would otherwise be
        called again by every render (and separately for ``form_data`` and
        ``field_html``), so the page showed a new value each time and the step
        submitted none. The drawn value goes into ``wizard_step_data`` the
        first time the step renders, as the text the widget shows, so the
        value on the page is the value the step submits. A value already in
        the step's data (typed by the user, or pinned earlier) is kept; plain
        initials are not stored.
        """
        steps = self._steps
        index = getattr(self, "wizard_step_index", 0)
        step_data = getattr(self, "wizard_step_data", None)
        if not steps or not isinstance(step_data, dict) or index >= len(steps):
            return
        step = steps[index]
        form_class = step.get("form_class")
        if not form_class:
            return
        step_name = step.get("name", "")
        current = step_data.get(step_name) or {}
        form_instance = form_class()
        pinned: Dict[str, Any] = {}
        for name, field in form_instance.fields.items():
            if name in current or not callable(field.initial):
                continue
            # Only a field-level callable counts: a form-level ``initial``
            # for this name wins in Django and is not re-evaluated.
            if name in form_instance.initial:
                continue
            pinned[name] = _submittable(field, initial_field_value(form_instance, name, field))
        if pinned:
            step_data[step_name] = {**current, **pinned}

    # ------------------------------------------------------------------
    # Field rendering
    # ------------------------------------------------------------------

    #: Widget classes that commit one value per user interaction and therefore
    #: belong on ``dj-change`` regardless of ``wizard_input_event``. Subclasses
    #: can extend this frozenset to cover custom widgets (e.g. a color-picker
    #: component that fires a single commit event). Using string class names
    #: avoids pulling ``django.forms`` into this module at import time.
    _CLICK_FIRED_WIDGET_CLASSES: ClassVar[frozenset[str]] = frozenset(
        {
            "RadioSelect",
            "CheckboxInput",
            "CheckboxSelectMultiple",
            "Select",
        }
    )

    def _default_dom_event_for(self, field: Any) -> str:
        """Pick the correct default ``dom_event`` for a form field's widget.

        Click-fired widgets (radio / checkbox / select) commit exactly one
        value per user interaction and belong on ``dj-change``. Text-stream
        widgets (TextInput / Textarea / etc.) use ``wizard_input_event`` so
        a wizard that opts into ``"dj-input"`` for text (#1095) doesn't
        accidentally also apply dj-input semantics to radios — which have
        no stream to fire on.

        Walks the widget's MRO so any subclass of an enumerated builtin
        (e.g. ``SelectMultiple``/``NullBooleanSelect`` subclassing
        ``Select``, or an app's ``MyRadioSelect`` subclassing
        ``RadioSelect``) inherits the commit-style default automatically —
        without forcing apps to register every subclass in
        ``_CLICK_FIRED_WIDGET_CLASSES`` themselves.
        """
        widget = getattr(field, "widget", None)
        if widget is not None:
            click_set = self._CLICK_FIRED_WIDGET_CLASSES
            for cls in type(widget).__mro__:
                if cls.__name__ in click_set:
                    return "dj-change"
        return self.wizard_input_event

    def as_live_field(
        self, field_name: str, event_name: str = "validate_field", **kwargs: Any
    ) -> str:
        """Render a form field as HTML with djust event bindings.

        Returns an HTML string containing the widget markup with
        ``<dom_event>="<event_name>"`` and ``name="<field_name>"`` so the
        field participates in real-time validation. (The name reaches the
        handler through ``name`` — ``getFieldName``'s second fallback. This
        docstring used to claim ``data-field="<field_name>"``; the adapters
        never emitted it, see ``BaseAdapter`` in ``frameworks.py`` — #2145.)

        ``dom_event`` is auto-picked from the field's widget class:

        * Text-stream widgets (TextInput, Textarea, NumberInput, EmailInput,
          URLInput, PasswordInput) default to the view's
          ``wizard_input_event`` class attribute (``"dj-change"`` by default;
          set to ``"dj-input"`` to fire on every keystroke, debounced
          client-side — required when fields can be pre-filled and submitted
          without an intermediate blur, per #1095).
        * Click-fired widgets (RadioSelect, CheckboxInput,
          CheckboxSelectMultiple, Select) always use ``"dj-change"``
          regardless of ``wizard_input_event`` — they commit one value per
          click, there's no stream to batch. Before this scoping, setting
          ``wizard_input_event = "dj-input"`` class-wide applied dj-input
          to radios too, which was semantically wrong and (pre-#1155)
          incurred an unnecessary 300ms debounce stall on every click.
        * Caller-passed ``dom_event="..."`` always wins — this is only a
          smarter default.

        Pre-render all fields in get_context_data() and pass as field_html
        dict — the Rust renderer cannot call Python methods with arguments
        from templates, so the rendering must happen in Python:

            context["field_html"] = {
                name: self.as_live_field(name)
                for name in form_instance.fields
            }

        Template usage::

            {{ field_html.first_name|safe }}

        Args:
            field_name:  Django form field name.
            event_name:  dj-change handler name (default: ``validate_field``).
            **kwargs:    Extra kwargs forwarded to the framework adapter.
        """
        from .frameworks import get_adapter

        current_index = getattr(self, "wizard_step_index", 0)
        if not self._steps or current_index >= len(self._steps):
            return ""
        step = self._steps[current_index]
        form_class = step.get("form_class")
        if not form_class:
            return ""
        step_name = step.get("name", "")
        self._pin_callable_initials()
        step_data = getattr(self, "wizard_step_data", {}).get(step_name, {})
        step_errors = getattr(self, "wizard_step_errors", {}).get(step_name, {})

        form_instance = form_class(data=step_data) if step_data else form_class()
        field = form_instance.fields.get(field_name)
        if not field:
            return ""

        # Membership, not ``.get(name, default)``: the default would call a
        # callable initial even when the step already holds the value.
        if field_name in step_data:
            value = step_data[field_name]
        else:
            value = initial_field_value(form_instance, field_name, field)
        errors = step_errors.get(field_name, [])

        adapter = get_adapter(kwargs.pop("framework", None))
        # setdefault would not overwrite a caller-passed None; coalesce explicitly
        # so attrs[<dom_event>] never receives None and produces broken HTML.
        # Widget-aware default (#1156): dj-change for click-fired widgets,
        # wizard_input_event for text streams.
        if kwargs.get("dom_event") is None:
            kwargs["dom_event"] = self._default_dom_event_for(field)
        return adapter.render_field(
            field, field_name, value, errors, event_name=event_name, **kwargs
        )

    # ------------------------------------------------------------------
    # Template context
    # ------------------------------------------------------------------

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        """Inject wizard state into the template context."""
        # super() resolves to LiveView.get_context_data() at runtime (mixin MRO).
        context: Dict[str, Any] = super().get_context_data(**kwargs)  # type: ignore[misc]

        # Guard: the Rust bridge may call get_context_data() before mount()
        # initialises instance attributes.  Use getattr() with safe defaults.
        total = len(self._steps)
        self._pin_callable_initials()
        current_index = getattr(self, "wizard_step_index", 0)
        completed_steps = getattr(self, "wizard_completed_steps", [])
        step_data = getattr(self, "wizard_step_data", {})
        step_errors = getattr(self, "wizard_step_errors", {})

        # Build step list with status flags for the step-indicator UI
        steps = [
            {
                "name": step["name"],
                "title": step.get("title", ""),
                "index": i,
                "is_current": i == current_index,
                "is_completed": i in completed_steps,
            }
            for i, step in enumerate(self._steps)
        ]

        current_step = self._steps[current_index] if total > 0 else {}
        current_name = current_step.get("name", "")
        progress_percent = math.floor((current_index / total) * 100) if total > 0 else 0

        # Build form_data, form_choices, form_required, and pre-rendered field_html
        # for the current step.  Passing rendered HTML strings (field_html) rather
        # than BoundField / Form objects avoids Rust renderer limitations.
        form_data: dict = {}
        form_choices: dict = {}
        form_required: dict = {}
        field_html: dict = {}
        form_class = current_step.get("form_class")
        if form_class:
            current_step_data = step_data.get(current_name, {})
            form_instance = (
                form_class(data=current_step_data) if current_step_data else form_class()
            )
            # #1097: opt-in field_html filter. Per-step "rendered_fields" wins
            # over the class-level default. None = render all (legacy behavior).
            rendered_filter = current_step.get("rendered_fields", self.wizard_rendered_fields)
            for fname, field in form_instance.fields.items():
                if fname in current_step_data:
                    val = current_step_data[fname]
                else:
                    val = initial_field_value(form_instance, fname, field)
                form_data[fname] = val if val is not None else ""
                form_required[fname] = bool(field.required)
                if hasattr(field, "choices"):
                    form_choices[fname] = [
                        {"value": str(k), "label": str(v)} for k, v in field.choices if str(k)
                    ]
                if rendered_filter is None or fname in rendered_filter:
                    field_html[fname] = self.as_live_field(fname, event_name="validate_field")

        provide_context_items(
            self,
            context,
            WIZARD_PROVIDER.name,
            {
                "current_step": {
                    "name": current_name,
                    "title": current_step.get("title", ""),
                    "index": current_index,
                },
                "total_steps": total,
                "progress_percent": progress_percent,
                "steps": steps,
                "can_go_back": current_index > 0,
                "can_go_forward": current_index in completed_steps,
                "is_first_step": current_index == 0,
                "is_last_step": current_index == total - 1 if total > 0 else True,
                "form_data": form_data,
                "form_choices": form_choices,
                "form_required": form_required,
                "field_html": field_html,
                "step_data": dict(step_data),
                "step_errors": step_errors.get(current_name, {}),
            },
        )
        # The choices as flat names too (``borough_choices``), so a template
        # can read either that or ``form_choices.borough`` (#4177). They
        # depend on the current step's form, so they cannot be provider keys
        # declared on the class: they are plain context entries, like what a
        # view's own ``get_context_data()`` returns. A name the context
        # already holds (a declared field, a provider key such as
        # ``form_choices`` for a field named ``form``) is left as it is, and
        # a view's own ``get_context_data()`` can still replace one after
        # ``super()``.
        for fname, choices in form_choices.items():
            flat_name = f"{fname}_choices"
            if flat_name not in context:
                context[flat_name] = choices
        return context

    # ------------------------------------------------------------------
    # Validation (internal)
    # ------------------------------------------------------------------

    def _validate_current_step(self) -> bool:
        """Validate the current step using its form_class.

        Returns True if valid or if the step has no form_class (informational
        steps are always valid).  Validation errors are stored in
        wizard_step_errors so templates can render them immediately.

        Important: validated data is NOT stored back as cleaned_data.
        Django's cleaned_data contains Python objects (datetime.date,
        Decimal, …) that are not JSON-serializable.  djust serialises public
        state to JSON between events, so storing non-serialisable objects
        causes them to become None on the next event.  Keep the original
        string input in wizard_step_data and parse in on_wizard_complete().
        """
        if not self._steps:
            return True

        step = self._steps[self.wizard_step_index]
        step_name = step["name"]
        form_class = step.get("form_class")

        if form_class is None:
            return True  # Informational step — no form, always valid

        form = form_class(data=self.wizard_step_data.get(step_name, {}))
        if form.is_valid():
            self.wizard_step_errors.pop(step_name, None)
            return True

        self.wizard_step_errors[step_name] = {
            field: list(errors) for field, errors in form.errors.items()
        }
        return False

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    @event_handler()
    def next_step(self, **kwargs: Any) -> None:
        """Validate the current step and advance to the next one.

        A step rendered as ``<form dj-submit="next_step">`` posts its fields as
        keyword arguments. The ones the current step's form declares are merged
        into ``wizard_step_data`` first, so the step is validated against what
        was submitted, whether or not each field also sent a ``validate_field``
        event (#3964). Anything else in the post (the CSRF token, another
        step's field names) is ignored.
        """
        if not self._steps or self.wizard_step_index >= len(self._steps) - 1:
            return
        if not self._store_submitted_fields(kwargs):
            return
        if self._validate_current_step():
            step_name = self._steps[self.wizard_step_index]["name"]
            # Before the step moves on: a hook that raises (a failed save) leaves the
            # person on the step they filled in, not one ahead of what was stored.
            self.on_step_saved(step_name, self._declared_step_data(step_name))
            if self.wizard_step_index not in self.wizard_completed_steps:
                self.wizard_completed_steps.append(self.wizard_step_index)
            self.wizard_step_index += 1

    def on_step_saved(self, step_name: str, data: dict[str, Any]) -> None:
        """Called when ``next_step`` has validated a step, just before it moves on.

        Override it to save progress as the person goes (and pair it with
        ``get_wizard_initial()`` / ``get_wizard_step()`` to resume), instead of
        overriding the handlers. *data* is the step's raw submitted values, as
        in ``on_wizard_complete()``, limited to the fields the step's form declares
        (a name the page made up through ``validate_field`` is not handed on). It
        runs once per successful ``next_step``: after ``prev_step`` and ``next_step``
        again it runs again for the same step, so make the save an update, not an
        append. The last step has no ``next_step``; ``on_wizard_complete()`` is its
        hook. The default does nothing (#3965).
        """

    def _declared_step_data(self, step_name: str) -> dict[str, Any]:
        """The stored data of step *step_name*, without keys its form does not declare."""
        step: dict[str, Any] = next((s for s in self._steps if s.get("name") == step_name), {})
        form_class = step.get("form_class")
        held = self.wizard_step_data.get(step_name, {})
        if form_class is None:
            return {}
        names = form_class().fields
        return {key: value for key, value in held.items() if key in names}

    @event_handler()
    def prev_step(self, **kwargs: Any) -> None:
        """Go back one step without validation."""
        if self.wizard_step_index > 0:
            self.wizard_step_index -= 1

    @event_handler()
    def go_to_step(self, step_index: int = 0, **kwargs: Any) -> None:
        """Jump to a specific already-completed step for editing.

        Only allows jumping to completed steps or the current step to prevent
        skipping required validation.
        """
        if not self._steps or step_index < 0 or step_index >= len(self._steps):
            return
        if step_index in self.wizard_completed_steps or step_index == self.wizard_step_index:
            self.wizard_step_index = step_index

    def _store_step_fields(self, incoming: Mapping[str, Any]) -> bool:
        """Keep client-named fields of the current step, unless that takes the step's data past
        ``max_form_fields`` / ``max_form_data_size`` / ``max_form_members`` (#3834): ``wizard_step_data``
        outlives the frame that filled it and is bound to the step's form on every event. The field limit
        is the step's (a step is a form); the characters and members are the wizard's TOTAL, every step's
        data together (#3858). A refusal stores NOTHING of *incoming* and says so in the step's errors
        (``__all__``, Django's key for errors of no field); the next accepted event clears that message.
        True when *incoming* was stored."""
        step = self._steps[self.wizard_step_index]
        step_name = step["name"]
        data = self.wizard_step_data.setdefault(step_name, {})
        declared = getattr(step.get("form_class"), "base_fields", None) or ()
        beside = [
            held
            for held_name, held in self.wizard_step_data.items()
            if held_name != step_name and isinstance(held, Mapping)
        ]
        message = _form_data_bounds.refusal(data, incoming, declared, beside)
        earlier = self.__dict__.pop("_form_data_refusal", None)
        if message is not None:
            _form_data_bounds.warn(self, message)
            self._form_data_refusal = message
            self.wizard_step_errors[step_name] = {"__all__": [message]}
            return False
        if earlier is not None and self.wizard_step_errors.get(step_name) == {"__all__": [earlier]}:
            del self.wizard_step_errors[step_name]
        data.update(incoming)
        return True

    def _store_step_field(self, name: str, value: Any) -> bool:
        """Keep one client-named field of the current step (:meth:`_store_step_fields`).

        Any name is kept, declared or not: ``update_step_field`` / ``validate_field`` have always
        stored what the page sent (bounded, #3834), and the bounds tests pin that. Only the
        ``dj-submit`` path and the data ``on_step_saved`` receives are limited to the step's
        declared fields."""
        return self._store_step_fields({name: value})

    def _store_submitted_fields(self, submitted: Mapping[str, Any]) -> bool:
        """Merge what a step's form posted into ``wizard_step_data`` (#3964).

        Only the fields the CURRENT step's form has: the post of a ``dj-submit``
        also carries whatever else the browser sent (the CSRF token, hidden
        inputs), and a field of another step is not this step's to set. False
        when the bounds refused the merge, after which the step is not validated:
        the refusal is already in the step's errors.
        """
        step = self._steps[self.wizard_step_index]
        form_class = step.get("form_class")
        if form_class is None or not submitted:
            return True
        names = form_class().fields
        incoming = {name: value for name, value in submitted.items() if name in names}
        if not incoming:
            return True
        return self._store_step_fields(incoming)

    @event_handler()
    def update_step_field(self, field: str = "", value: Any = "", **kwargs: Any) -> None:
        """Store a single field value for the current step.

        Called by dj-change events on form inputs.  The ``field`` parameter
        comes from ``getFieldName`` (``09-event-binding.js:504``) — the
        ``data-field`` attribute if the template author wrote one, otherwise
        the element's ``name``, which is what ``as_live_field()`` sets.
        ``as_live_field()`` does not emit ``data-field`` (#2145).
        """
        if not field or not self._steps:
            return
        self._store_step_field(field, value)

    @event_handler()
    def validate_field(
        self, field: str = "", field_name: str = "", value: Any = "", **kwargs: Any
    ) -> None:
        """Store a field value triggered by as_live_field() dj-change events, and validate it.

        ``as_live_field()`` generates ``dj-change="validate_field"`` and
        ``name="<name>"``. The name arrives as ``field`` because
        the client's form-event binder (``09-event-binding.js``) hardcodes that
        key and resolves it via ``getFieldName`` — ``data-field`` if present,
        then the element's ``name`` (the branch that fires here, since the
        adapters emit ``name`` and not ``data-field``, #2145) — NOT because
        data-* attributes are mapped to parameters (they never are). The
        ``field_name`` parameter is accepted for backwards compatibility.

        The field is then cleaned the way ``FormMixin.validate_field`` cleans
        one: ``field.clean()`` and the form's ``clean_<name>()``. A failure is
        put in ``wizard_step_errors[step][field]`` right away, so the message
        shows while the person types, not only on Next (#3964). Only the one
        field is validated: the others may not have been filled in yet.
        """
        name = field or field_name
        if not name or not self._steps:
            return
        if not self._store_step_field(name, value):
            return
        self._validate_one_field(name)

    def _validate_one_field(self, name: str) -> None:
        """Clean the stored value of one field of the current step; keep or clear its error.

        Mirrors the per-field half of ``FormMixin.validate_field``. The other
        fields' errors, and the step's non-field errors, are left as they are.
        """
        step = self._steps[self.wizard_step_index]
        form_class = step.get("form_class")
        if form_class is None:
            return
        step_name = step["name"]
        form = form_class(data=self.wizard_step_data.get(step_name, {}))
        form_field = form.fields.get(name)
        if form_field is None:
            return
        errors = self.wizard_step_errors.get(step_name)
        if errors is not None and name in errors:
            del errors[name]
            if not errors:
                del self.wizard_step_errors[step_name]
        try:
            bound = form[name]
            cleaned = form_field.clean(
                form.get_initial_for_field(form_field, name) if form_field.disabled else bound.data
            )
            form.cleaned_data = {name: cleaned}
            clean_method = getattr(form, f"clean_{name}", None)
            if clean_method:
                clean_method()
        except ValidationError as exc:
            from .serialization import scrub_error_messages

            self.wizard_step_errors.setdefault(step_name, {})[name] = [
                str(message) for message in scrub_error_messages(form, name, exc.messages)
            ]

    @event_handler()
    def submit_wizard(self, **kwargs: Any) -> None:
        """Validate all steps and call on_wizard_complete() if everything passes.

        Security note: dj-click events can be replayed over the WebSocket so
        template-level restrictions on the submit button are insufficient.
        This handler guards against submission from any step other than the
        last one, and re-validates all previous steps before calling the hook.
        """
        if not self._steps:
            return

        last_index = len(self._steps) - 1
        if self.wizard_step_index != last_index:
            logger.warning(
                "submit_wizard called from step %d (not last step %d) — rejected",
                self.wizard_step_index,
                last_index,
            )
            return

        # The last step's form posts its fields to this handler, as a step's form
        # does to ``next_step`` (#3964).
        if not self._store_submitted_fields(kwargs):
            return

        if not self._validate_current_step():
            return

        # Re-validate all previous steps to guard against tampered WebSocket data
        for step_idx in range(last_index):
            step = self._steps[step_idx]
            form_class = step.get("form_class")
            if form_class:
                step_name = step["name"]
                form = form_class(data=self.wizard_step_data.get(step_name, {}))
                if not form.is_valid():
                    self.wizard_step_errors[step_name] = {
                        f: list(e) for f, e in form.errors.items()
                    }
                    self.wizard_step_index = step_idx
                    logger.warning("submit_wizard: re-validation failed for step %s", step_name)
                    return

        if self.wizard_step_index not in self.wizard_completed_steps:
            self.wizard_completed_steps.append(self.wizard_step_index)
        self.on_wizard_complete(self._declared_wizard_data())

    def _declared_wizard_data(self) -> dict[str, dict[str, Any]]:
        """``wizard_step_data`` for ``on_wizard_complete()``: each form step's declared fields.

        ``update_step_field`` / ``validate_field`` store any name the page sends (bounded,
        #3834), so the stored data can hold names no step declares, or another step's
        fields under this step. The hook is handed what ``on_step_saved`` is handed for
        each step, so the two agree (#3982).
        """
        return {
            step["name"]: self._declared_step_data(step["name"])
            for step in self._steps
            if step.get("form_class") is not None and step.get("name") in self.wizard_step_data
        }

    # ------------------------------------------------------------------
    # Hook for subclasses
    # ------------------------------------------------------------------

    def on_wizard_complete(self, step_data: dict[str, Any]) -> None:
        """Called when the wizard is fully completed and all steps are valid.

        Override this in your subclass to persist the collected data.

        Args:
            step_data:  ``{step_name: {field_name: raw_string_value}}`` for
                        every step that has a form_class, limited to the
                        fields each step's form declares (a name the page sent
                        through ``validate_field`` / ``update_step_field`` that
                        no step declares is not handed on, #3982).  Values are
                        the raw strings entered by the user, not cleaned_data
                        Python objects (see serialization note in module
                        docstring). ``self.wizard_step_data`` still holds
                        everything that was stored.

        Example::

            def on_wizard_complete(self, step_data):
                from django.db import transaction
                with transaction.atomic():
                    personal = step_data["personal"]
                    MyModel.objects.create(
                        first_name=personal["first_name"],
                        birth_date=date.fromisoformat(personal["date_of_birth"]),
                    )
        """
