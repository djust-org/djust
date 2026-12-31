"""GA-10 (#4524): Optimistic list mutations (JS helper) & typed structured handler payloads.

Covers:
1. ``@dataclass``, ``TypedDict``, and Django ``Form`` / ``ModelForm`` handler parameter
   contracts in ``_internal/transport/parameter_contract.py`` with value-free per-field ``field_errors``.
2. Single structured-payload flat form binding alongside nested payload dicts.
3. Parameter-contract manifest ``fields`` metadata and static checks (``V016``, ``T019``-``T022``).
4. Real WebSocket, SSE, HTTP fallback, and ``LiveViewTestClient`` dispatch & refusal parity.
5. ``JS.optimistic_append``, ``JS.optimistic_prepend``, ``JS.optimistic_remove`` serialization
   and tag/attribute safety validation.
"""

from __future__ import annotations

import abc
import json
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import NotRequired, Optional, Required, TypedDict

import pytest
from asgiref.sync import sync_to_async
from django import forms
from django.contrib.auth import get_user
from django.contrib.auth.models import Group, User
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator, RegexValidator
from django.test import Client, RequestFactory
from django.urls import path
from django.utils.functional import SimpleLazyObject

from djust import LiveView, state
from djust._internal.transport.parameter_contract import (
    ContractError,
    ParameterContract,
    ParameterError,
)
from djust._internal.transport.parameter_metadata import parameter_contract_manifest
from djust.checks.bindings import scan_owner
from djust._internal.render.template_bindings import django_engine
from djust.decorators import event_handler
from djust.js import JS
from djust.testing import LiveViewTestClient
from djust.tests import _per_turn_harness as harness
from djust.tests import http_fallback_matrix as matrix
from djust.tests.http_fallback_matrix import PAGE, post_event
from djust.validation import validate_handler_params, validated_call_arguments

MODULE = __name__


# ---------------------------------------------------------------------------
# Structured payload declarations (module scope for get_type_hints)
# ---------------------------------------------------------------------------


@dataclass
class AddressPayload:
    city: str
    zip_code: int


@dataclass
class TaskPayload:
    title: str
    priority: int = 1
    due: Optional[date] = None
    budget: Decimal = Decimal("0")
    done: bool = False
    address: Optional[AddressPayload] = None

    def __post_init__(self) -> None:
        if self.priority < 1 or self.priority > 5:
            raise ValueError("priority out of range: %s" % self.priority)


class TagDict(TypedDict):
    name: str
    weight: NotRequired[int]


class PartialFilterDict(TypedDict, total=False):
    query: Required[str]
    limit: int
    tags: list[TagDict]


class TaskForm(forms.Form):
    title = forms.CharField(min_length=3, max_length=100)
    priority = forms.IntegerField(min_value=1, max_value=5)
    urgent = forms.BooleanField(required=False)
    labels = forms.MultipleChoiceField(
        choices=[("bug", "Bug"), ("feat", "Feature")],
        required=False,
    )


class UserExplicitModelForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["username", "email"]


class UserAllModelForm(forms.ModelForm):
    class Meta:
        model = User
        fields = "__all__"


@dataclass
class CyclicNode:
    name: str
    child: Optional["CyclicNode"] = None


@dataclass
class AbstractPayload(abc.ABC):
    title: str

    @abc.abstractmethod
    def run(self) -> None:
        pass


@dataclass
class ReservedFieldPayload:
    _internal: str


@dataclass
class UnsupportedFieldPayload:
    tags: set[str]


class ReservedTypedDict(TypedDict):
    view_id: str


class UnsupportedTypedDict(TypedDict):
    items: frozenset[int]


class EmptyForm(forms.Form):
    pass


# ---------------------------------------------------------------------------
# 1. Unit tests for @dataclass, TypedDict, and Django Form contracts
# ---------------------------------------------------------------------------


class _UnitTarget:
    @event_handler()
    def create_task(self, payload: TaskPayload) -> TaskPayload:
        return payload

    @event_handler()
    def create_on_board(self, payload: TaskPayload, board_id: int) -> tuple[TaskPayload, int]:
        return payload, board_id

    @event_handler()
    def batch_tasks(self, items: list[TaskPayload]) -> list[TaskPayload]:
        return items

    @event_handler()
    def apply_filter(self, filt: PartialFilterDict) -> PartialFilterDict:
        return filt

    @event_handler()
    def submit_task_form(self, form: TaskForm) -> TaskForm:
        return form

    @event_handler()
    def submit_user_model_form(self, form: UserExplicitModelForm) -> UserExplicitModelForm:
        return form

    @event_handler()
    def optional_task(self, payload: Optional[TaskPayload] = None) -> Optional[TaskPayload]:
        return payload


def test_dataclass_contract_valid_nested_and_flat():
    target = _UnitTarget()
    contract = ParameterContract.compile(target.create_task)
    meta = contract.metadata()
    assert len(meta) == 1
    assert meta[0]["name"] == "payload"
    assert meta[0]["type"] == "dataclass[TaskPayload]"
    assert meta[0]["fields"] == ["title", "priority", "due", "budget", "done", "address"]

    # Nested dict payload with string coercions
    bound = contract.bind(
        {
            "payload": {
                "title": "Ship GA-10",
                "priority": "3",
                "due": "2026-12-31",
                "budget": "42.50",
                "done": "yes",
                "address": {"city": "NYC", "zip_code": "10001"},
            }
        }
    )
    val = bound.arguments["payload"]
    assert isinstance(val, TaskPayload)
    assert val.title == "Ship GA-10"
    assert val.priority == 3
    assert val.due == date(2026, 12, 31)
    assert val.budget == Decimal("42.50")
    assert val.done is True
    assert val.address == AddressPayload(city="NYC", zip_code=10001)

    # Flat form-style payload auto-packs into single structured parameter
    flat_bound = contract.bind({"title": "Flat form task", "priority": "2"})
    flat_val = flat_bound.arguments["payload"]
    assert isinstance(flat_val, TaskPayload)
    assert flat_val.title == "Flat form task"
    assert flat_val.priority == 2
    assert flat_val.done is False

    # Mixed flat fields + sibling scalar parameter (e.g. dj-value-board-id)
    board_contract = ParameterContract.compile(target.create_on_board)
    mixed = board_contract.bind({"title": "Board item", "priority": "4", "board_id": "9"})
    assert mixed.arguments["payload"].title == "Board item"
    assert mixed.arguments["payload"].priority == 4
    assert mixed.arguments["board_id"] == 9


def test_dataclass_field_errors_are_structured_and_value_free():
    target = _UnitTarget()
    contract = ParameterContract.compile(target.create_task)

    # Missing required field + bad nested field type (secret must NOT appear in message)
    with pytest.raises(ParameterError) as exc_info:
        contract.bind(
            {
                "payload": {
                    "priority": "SECRET_INT",
                    "address": {"city": "NYC", "zip_code": "SECRET_ZIP"},
                }
            }
        )
    err = exc_info.value
    assert "SECRET_INT" not in err.public_message
    assert "SECRET_ZIP" not in err.public_message
    assert err.field_errors["title"] == ["This field is required."]
    assert err.field_errors["priority"] == ["Expected int."]
    assert err.field_errors["address.zip_code"] == ["Expected int."]
    assert "SECRET_INT" not in json.dumps(err.field_errors)
    assert "SECRET_ZIP" not in json.dumps(err.field_errors)

    # Undeclared key refused
    with pytest.raises(ParameterError) as extra_exc:
        contract.bind({"payload": {"title": "OK", "secret_extra": "boom"}})
    assert "__all__" in extra_exc.value.field_errors
    assert "secret_extra" not in json.dumps(extra_exc.value.field_errors)

    # __post_init__ ValueError is value-free
    with pytest.raises(ParameterError) as post_exc:
        contract.bind({"payload": {"title": "OK", "priority": "999"}})
    assert post_exc.value.field_errors == {"__all__": ["Payload failed validation."]}
    assert "999" not in post_exc.value.public_message


def test_list_and_optional_dataclass():
    target = _UnitTarget()
    batch = ParameterContract.compile(target.batch_tasks)
    bound = batch.bind({"items": [{"title": "One", "priority": "1"}, {"title": "Two"}]})
    assert [t.title for t in bound.arguments["items"]] == ["One", "Two"]

    opt = ParameterContract.compile(target.optional_task)
    assert opt.bind({"payload": None}).arguments["payload"] is None
    assert opt.bind({"payload": {"title": "Present"}}).arguments["payload"].title == "Present"


def test_typeddict_required_notrequired_and_errors():
    target = _UnitTarget()
    contract = ParameterContract.compile(target.apply_filter)
    meta = contract.metadata()
    assert meta[0]["type"] == "TypedDict[PartialFilterDict]"
    assert meta[0]["fields"] == ["query", "limit", "tags"]

    bound = contract.bind(
        {"filt": {"query": "django", "limit": "20", "tags": [{"name": "live", "weight": "5"}]}}
    )
    assert bound.arguments["filt"] == {
        "query": "django",
        "limit": 20,
        "tags": [{"name": "live", "weight": 5}],
    }

    # Flat binding works for TypedDict too
    flat = contract.bind({"query": "flat", "limit": "10"})
    assert flat.arguments["filt"] == {"query": "flat", "limit": 10}

    # Missing required key + invalid optional key
    with pytest.raises(ParameterError) as exc_info:
        contract.bind({"filt": {"limit": "not-a-number"}})
    assert exc_info.value.field_errors["query"] == ["This field is required."]
    assert exc_info.value.field_errors["limit"] == ["Expected int."]


def test_django_form_and_modelform_contract():
    target = _UnitTarget()
    contract = ParameterContract.compile(target.submit_task_form)
    meta = contract.metadata()
    assert meta[0]["type"] == "Form[TaskForm]"
    assert meta[0]["fields"] == ["title", "priority", "urgent", "labels"]

    # Valid flat form submit (including multi-select list and bool checkbox)
    bound = contract.bind(
        {"title": "Fix bug", "priority": "2", "urgent": True, "labels": ["bug", "feat"]}
    )
    form = bound.arguments["form"]
    assert isinstance(form, TaskForm)
    assert form.is_valid()
    assert form.cleaned_data == {
        "title": "Fix bug",
        "priority": 2,
        "urgent": True,
        "labels": ["bug", "feat"],
    }

    # Invalid form returns per-field Django validation messages in field_errors
    with pytest.raises(ParameterError) as exc_info:
        contract.bind({"title": "ab", "priority": "99"})
    assert "title" in exc_info.value.field_errors
    assert "priority" in exc_info.value.field_errors

    # Undeclared extra key rejected
    with pytest.raises(ParameterError) as extra_exc:
        contract.bind({"title": "Valid title", "priority": "2", "admin_override": "1"})
    assert "__all__" in extra_exc.value.field_errors

    # Concrete ModelForm with explicit fields compiles cleanly
    mf_contract = ParameterContract.compile(target.submit_user_model_form)
    assert mf_contract.metadata()[0]["fields"] == ["username", "email"]


@pytest.mark.parametrize(
    "annotation,match",
    [
        (CyclicNode, "Recursive dataclass"),
        (AbstractPayload, "Abstract dataclass"),
        (ReservedFieldPayload, "reserved name"),
        (UnsupportedFieldPayload, "Unsupported annotation"),
        (ReservedTypedDict, "reserved name"),
        (UnsupportedTypedDict, "Unsupported annotation"),
        (EmptyForm, "concrete Form subclass"),
        (forms.Form, "concrete Form subclass"),
        (UserAllModelForm, "fields='__all__'"),
    ],
)
def test_invalid_structured_declarations_raise_contract_error(annotation, match):
    def bad(payload):
        pass

    bad.__annotations__ = {"payload": annotation}
    with pytest.raises(ContractError, match=match):
        ParameterContract.compile(bad)


def test_validation_helper_surfaces_field_errors():
    target = _UnitTarget()
    result = validate_handler_params(
        target.create_task, {"title": "OK", "priority": "bad"}, "create_task"
    )
    assert result["valid"] is False
    assert result["field_errors"] == {"priority": ["Expected int."]}

    ok = validate_handler_params(
        target.create_task, {"title": "OK", "priority": "2"}, "create_task"
    )
    assert ok["valid"] is True
    assert ok["field_errors"] == {}
    args, kwargs = validated_call_arguments(ok)
    assert args == (TaskPayload(title="OK", priority=2),)
    assert kwargs == {}


# ---------------------------------------------------------------------------
# 2. LiveView + static binding checks + WS / SSE / HTTP / TestClient parity
# ---------------------------------------------------------------------------


class TypedPayloadView(LiveView):
    exposure_policy = "explicit"
    login_required = False
    template = PAGE % (
        '<ul id="tasks">'
        "{% for task in tasks %}<li>{{ task.title }} (p{{ task.priority }})</li>{% endfor %}"
        "</ul>"
        '<form dj-submit="create_task">'
        '<input name="title" value="">'
        '<input name="priority" value="1">'
        '<button type="submit">Add</button>'
        "</form>"
        '<form dj-submit="submit_form_payload">'
        '<input name="title" value="">'
        '<input name="priority" value="1">'
        '<button type="submit">Form Add</button>'
        "</form>"
        '<button dj-click="create_task" dj-value-payload:object=\'{"title":"Quick","priority":2}\'>Quick</button>'
        '<form dj-submit=\'[["optimistic_append",{"to":"#tasks","from_input":"#t"}],["push",{"event":"create_task"}]]\'>'
        '<input id="t" name="title" value="">'
        '<button type="submit">Optimistic Add</button>'
        "</form>"
        '<p id="filter-q">{{ last_filter }}</p>'
    )

    tasks = state(default_factory=list, persist="server")
    last_filter = state("", persist="server")

    @event_handler()
    def create_task(self, payload: TaskPayload) -> None:
        self.tasks = [*self.tasks, {"title": payload.title, "priority": payload.priority}]

    @event_handler()
    def submit_form_payload(self, form: TaskForm) -> None:
        self.tasks = [
            *self.tasks,
            {"title": form.cleaned_data["title"], "priority": form.cleaned_data["priority"]},
        ]

    @event_handler()
    def filter_tasks(self, filt: PartialFilterDict) -> None:
        self.last_filter = f"{filt['query']}:{filt.get('limit', 0)}"


urlpatterns = [path("typed/", TypedPayloadView.as_view()), *matrix.urlpatterns]


@pytest.fixture
def routes():
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE, ALLOWED_HOSTS=["*"]):
        yield


def test_static_binding_checks_accept_flat_form_and_object_hint_and_submit_chain():
    engine = django_engine()
    assert engine is not None
    report = scan_owner(TypedPayloadView, "view", engine, {})
    findings = [f for r in report.results for f in r.findings]
    assert findings == [], [(f.check_id, f.message) for f in findings]


def test_manifest_includes_fields_only_for_structured_params():
    view = TypedPayloadView()
    manifest = parameter_contract_manifest(view)
    assert manifest["version"] == 2
    by_name = {p["name"]: p for c in manifest["contracts"] for p in c["parameters"]}
    assert by_name["payload"]["fields"] == ["title", "priority", "due", "budget", "done", "address"]
    assert by_name["form"]["fields"] == ["title", "priority", "urgent", "labels"]
    assert by_name["filt"]["fields"] == ["query", "limit", "tags"]


def test_liveview_test_client_typed_payload_and_field_errors():
    client = LiveViewTestClient(TypedPayloadView)
    client.mount()

    ok = client.send_event("create_task", title="From TestClient", priority="4")
    assert ok["success"] is True
    assert client.view_instance.tasks == [{"title": "From TestClient", "priority": 4}]

    bad = client.send_event("create_task", title="Bad", priority="nope")
    assert bad["success"] is False
    assert bad["validation_details"]["field_errors"] == {"priority": ["Expected int."]}

    bad_form = client.send_event("submit_form_payload", title="x", priority="9")
    assert bad_form["success"] is False
    assert "title" in bad_form["validation_details"]["field_errors"]
    assert "priority" in bad_form["validation_details"]["field_errors"]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_websocket_typed_payload_and_field_errors(routes):
    key = await sync_to_async(harness.new_session_key)()
    comm, mount = await harness.mount_view(TypedPayloadView, key)
    try:
        assert mount["parameter_contracts"]["version"] == 2
        # Valid flat submit over WS
        frame = await harness.event(comm, "create_task", {"title": "WS Task", "priority": "3"})
        assert frame["type"] != "error", frame
        assert "WS Task (p3)" in json.dumps(frame)

        # Valid Django Form payload over WS
        form_frame = await harness.event(
            comm, "submit_form_payload", {"title": "WS Form Task", "priority": "5"}
        )
        assert form_frame["type"] != "error", form_frame
        assert "WS Form Task (p5)" in json.dumps(form_frame)

        # Invalid payload returns structured field_errors over WS without echoing value
        err = await harness.event(comm, "create_task", {"priority": "SECRET_BAD_INT"})
        assert err["type"] == "error"
        details = err["validation_details"]
        assert details["field_errors"]["title"] == ["This field is required."]
        assert details["field_errors"]["priority"] == ["Expected int."]
        assert "SECRET_BAD_INT" not in json.dumps(err)
    finally:
        await comm.disconnect()


@pytest.mark.django_db(transaction=True)
def test_http_fallback_typed_payload_and_field_errors(routes):
    client = Client()
    got = client.get("/typed/")
    assert got.status_code == 200

    ok = post_event(client, "/typed/", "create_task", {"title": "HTTP Task", "priority": "2"})
    assert ok.status_code == 200, ok.content[:300]
    assert "HTTP Task (p2)" in ok.content.decode()

    bad = post_event(client, "/typed/", "submit_form_payload", {"title": "a", "priority": "99"})
    assert bad.status_code == 400
    body = json.loads(bad.content)
    assert "title" in body["validation_details"]["field_errors"]
    assert "priority" in body["validation_details"]["field_errors"]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_sse_typed_payload_and_field_errors(routes):
    from djust.sse import DjustSSEMessageView, DjustSSEStreamView, _sse_sessions

    from .test_sse_runtime_convergence_1887 import _drain

    def request_for(method: str, target: str, body, key: str | None = None):
        factory = RequestFactory()
        if method == "GET":
            made = factory.get(target, data=body)
        else:
            made = factory.post(target, data=json.dumps(body), content_type="application/json")
        made.session = SessionStore(key)
        if key is None:
            made.session.create()
        made.session = SessionStore(made.session.session_key)
        made.user = SimpleLazyObject(lambda: get_user(made))
        made.tenant = None
        return made

    sid = str(uuid.uuid4())
    first = await sync_to_async(request_for)(
        "GET",
        f"/djust/sse/{sid}/",
        {"view": f"{MODULE}.TypedPayloadView", "_djust_url": "/typed/"},
    )
    assert (await DjustSSEStreamView().get(first, session_id=sid)).status_code == 200
    key = first.session.session_key
    session = _sse_sessions[sid]
    try:
        _drain(session)
        # Valid TypedDict payload over SSE
        posted = await sync_to_async(request_for)(
            "POST",
            f"/djust/sse/{sid}/message/",
            {"type": "event", "event": "filter_tasks", "params": {"query": "sse", "limit": "7"}},
            key,
        )
        await DjustSSEMessageView().post(posted, session_id=sid)
        frames = _drain(session)
        assert any("sse:7" in json.dumps(f) for f in frames), frames

        # Invalid dataclass payload over SSE returns error frame with field_errors
        bad_post = await sync_to_async(request_for)(
            "POST",
            f"/djust/sse/{sid}/message/",
            {"type": "event", "event": "create_task", "params": {"priority": "bad"}},
            key,
        )
        await DjustSSEMessageView().post(bad_post, session_id=sid)
        err_frames = [f for f in _drain(session) if f.get("type") == "error"]
        assert err_frames
        assert err_frames[-1]["validation_details"]["field_errors"]["title"] == [
            "This field is required."
        ]
        assert err_frames[-1]["validation_details"]["field_errors"]["priority"] == ["Expected int."]
    finally:
        _sse_sessions.pop(sid, None)


# ---------------------------------------------------------------------------
# 3. JS.optimistic_append / optimistic_prepend / optimistic_remove (Python API)
# ---------------------------------------------------------------------------


def test_js_optimistic_list_commands_serialize_and_chain():
    append_chain = JS.optimistic_append(
        "#tasks",
        template="#task-tpl",
        fields={"title": "#task-title", "badge": "Pending"},
        class_name="opacity-60",
        attrs={"data-temp": "1"},
        clear_input=True,
    ).push("create_task")
    ops = json.loads(str(append_chain))
    assert ops == [
        [
            "optimistic_append",
            {
                "to": "#tasks",
                "template": "#task-tpl",
                "fields": {"title": "#task-title", "badge": "Pending"},
                "class_name": "opacity-60",
                "attrs": {"data-temp": "1"},
                "clear_input": True,
            },
        ],
        ["push", {"event": "create_task"}],
    ]

    prepend_chain = JS.optimistic_prepend(
        "#feed",
        tag="article",
        from_input="#composer",
        clear_input=True,
    ).push("post_message")
    assert json.loads(str(prepend_chain))[0] == [
        "optimistic_prepend",
        {"to": "#feed", "tag": "article", "from_input": "#composer", "clear_input": True},
    ]

    remove_chain = JS.optimistic_remove(closest="li", pending_class="removing").push(
        "delete_task", value={"id": 42}
    )
    assert json.loads(str(remove_chain)) == [
        ["optimistic_remove", {"closest": "li", "pending_class": "removing"}],
        ["push", {"event": "delete_task", "value": {"id": 42}}],
    ]


@pytest.mark.parametrize("bad_tag", ["script", "IFRAME", "style", "div onclick=x", "123"])
def test_js_optimistic_rejects_unsafe_tags(bad_tag):
    with pytest.raises(ValueError, match="tag"):
        JS.optimistic_append("#tasks", tag=bad_tag, text="x")


@pytest.mark.parametrize("bad_attr", ["onclick", "ONERROR", "style", "href", "src", "1bad"])
def test_js_optimistic_rejects_unsafe_attrs(bad_attr):
    with pytest.raises(ValueError, match="attribute"):
        JS.optimistic_prepend("#tasks", text="x", attrs={bad_attr: "alert(1)"})


class GroupForm(forms.Form):
    group = forms.ModelChoiceField(queryset=Group.objects.all())


class EchoForm(forms.Form):
    color = forms.ChoiceField(choices=[("r", "Red")])
    several = forms.MultipleChoiceField(choices=[("r", "Red")])
    code = forms.CharField(validators=[RegexValidator("^[0-9]+$", "%(value)s is not a code.")])
    short = forms.CharField(validators=[MaxLengthValidator(3)])


@dataclass
class RangePayload:
    low: int
    high: int

    def __post_init__(self) -> None:
        if self.low > self.high:
            raise ValidationError({"high": "Must not be below low."})


class DatabaseFormView(LiveView):
    login_required = False
    template = PAGE % "<p>{{ out }}</p>"
    out = state("")

    @event_handler()
    def pick(self, form: GroupForm) -> None:
        self.out = "picked " + form.cleaned_data["group"].name

    @event_handler()
    def span(self, payload: RangePayload) -> None:
        self.out = "span"


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_form_that_queries_the_database_works_over_websocket(routes):
    group = await Group.objects.acreate(name="staff")
    key = await sync_to_async(harness.new_session_key)()
    comm, _mount = await harness.mount_view(DatabaseFormView, key)
    try:
        picked = await harness.event(comm, "pick", {"group": str(group.pk)})
        refused = await harness.event(comm, "pick", {"group": "98765"})
        span = await harness.event(comm, "span", {"low": "5", "high": "1"})
    finally:
        await comm.disconnect()
    assert "picked staff" in json.dumps(picked)
    assert refused["validation_details"]["field_errors"].keys() == {"group"}
    assert span["validation_details"]["field_errors"] == {"high": ["Must not be below low."]}


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_form_is_validated_inside_the_sync_turn_wrapper(routes):
    """Its queries need what the wrapper sets for the caller, as the handler's do."""
    from contextlib import contextmanager

    from djust.config import config

    group = await Group.objects.acreate(name="staff")
    inside = []
    seen = []

    @contextmanager
    def wrapper(view, step, turn):
        inside.append(step)
        try:
            yield
        finally:
            inside.pop()

    def clean_group(form):
        seen.append(list(inside))
        return form.cleaned_data["group"]

    previous = config.get("sync_turn_wrapper")
    key = await sync_to_async(harness.new_session_key)()
    comm, _mount = await harness.mount_view(DatabaseFormView, key)
    GroupForm.clean_group = clean_group
    config.set("sync_turn_wrapper", wrapper)
    try:
        await harness.event(comm, "pick", {"group": str(group.pk)})
    finally:
        config.set("sync_turn_wrapper", previous)
        del GroupForm.clean_group
        await comm.disconnect()
    assert seen == [["event"]]


def test_form_errors_do_not_repeat_the_submitted_value():
    class View:
        def save(self, form: EchoForm) -> None: ...

    with pytest.raises(ParameterError) as refused:
        ParameterContract.compile(View().save).bind(
            {"color": "SECRET", "several": ["SECRET"], "code": "SECRET", "short": "SECRET"}
        )
    errors = refused.value.field_errors
    assert "SECRET" not in json.dumps(errors)
    assert errors["color"] == errors["several"] == errors["code"] == ["Enter a valid value."]
    assert "at most 3 characters" in errors["short"][0]
