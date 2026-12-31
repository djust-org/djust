"""``DJUST_CONFIG["tracing"]``: spans, histograms, ``Server-Timing`` and the endpoint split.

Real transports are driven end to end; OpenTelemetry's in-memory exporters stand in
for a collector. No assertion is about how long anything took.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client, override_settings
from django.urls import include, path

from djust import LiveView, state, turns
from djust._internal.state import held_rows as _held_rows
from djust.api.registry import register_api_view, reset_registry
from djust.decorators import event_handler, permission_required
from djust.observability import timings, tracing
from djust.sse import sse_urlpatterns
from djust.testing import open_live_page
from djust.turns import Refuse, Turn, run_turn

pytest.importorskip("opentelemetry.sdk")

from opentelemetry import trace as otel_trace  # noqa: E402
from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

pytestmark = pytest.mark.django_db(transaction=True)

MOD = __name__
SECRET = "hunter2-secret"


class TracedView(LiveView):
    api_name = "traced"
    template = '<div dj-root dj-id="0">n={{ n }} groups={{ groups }}</div>'
    n = state(0)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["groups"] = Group.objects.count()
        return context

    @event_handler(expose_api=True)
    def bump(self, note: str = ""):
        list(Group.objects.filter(name=note))
        with otel_trace.get_tracer(
            "app", tracer_provider=PROVIDERS["tracer"]
        ).start_as_current_span("app-work"):
            self.n += 1

    @event_handler()
    async def abump(self):
        self.n += 1

    @event_handler()
    def boom(self):
        raise ValueError(SECRET)

    @event_handler()
    def forbid(self):
        raise PermissionDenied(SECRET)

    @event_handler()
    @permission_required("auth.no_such_permission")
    def locked(self):
        self.n += 1

    @event_handler()
    def create(self):
        Group.objects.create(name="created")
        self.n += 1

    @event_handler()
    def work(self):
        self.start_async(self._work)

    def _work(self):
        return 1

    def handle_async_result(self, name, result=None, error=None):
        self.n += 10


setattr(sys.modules[MOD], "TracedView", TracedView)
urlpatterns = [path("traced/", TracedView.as_view()), path("djust/", include(sse_urlpatterns))]

PROVIDERS: dict = {}


async def refuse_all(turn, next):
    return Refuse.deny()


async def pass_through(turn, next):
    return await next(turn)


@pytest.fixture(autouse=True)
def settings_for_tracing():
    turns.reset_chain()
    timings._clear_timings()
    with override_settings(
        ROOT_URLCONF=MOD,
        LIVEVIEW_ALLOWED_MODULES=[MOD],
        DJUST_CONFIG={"tracing": True},
        ALLOWED_HOSTS=["*"],
    ):
        yield
    turns.reset_chain()
    timings._clear_timings()


@pytest.fixture(autouse=True)
def otel(monkeypatch):
    """In-memory providers bound to djust's instruments (not the process-wide ones)."""
    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    meter_provider = MeterProvider(metric_readers=[reader])
    PROVIDERS.update(tracer=tracer_provider, reader=reader)
    monkeypatch.setitem(tracing._bound, "api", tracing._Otel(tracer_provider, meter_provider))
    yield exporter
    PROVIDERS.clear()


def _spans(exporter, prefix="djust."):
    return [s for s in exporter.get_finished_spans() if s.name.startswith(prefix)]


def _named(exporter, name):
    found = [s for s in exporter.get_finished_spans() if s.name == name]
    assert found, (name, [s.name for s in exporter.get_finished_spans()])
    return found[-1]


def _children(exporter, parent):
    return [
        s
        for s in exporter.get_finished_spans()
        if s.parent is not None and s.parent.span_id == parent.context.span_id
    ]


def _points():
    data = PROVIDERS["reader"].get_metrics_data()
    return {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


async def _live():
    from asgiref.sync import sync_to_async

    page = await sync_to_async(open_live_page)("/traced/")
    return await page.connect(timeout=30)


async def _until(condition):
    """Wait for a condition a background task will reach (a hung turn hits the deadline)."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


# --------------------------------------------------------------------------- #
# WebSocket
# --------------------------------------------------------------------------- #


async def test_a_socket_event_is_one_trace_split_into_phases(otel):
    live = await _live()
    otel.clear()
    await live.send_event("bump", {"note": SECRET})
    await live.disconnect()

    turn = _named(otel, "djust.event TracedView.bump")
    assert turn.parent is None
    assert turn.kind is otel_trace.SpanKind.SERVER
    assert turn.attributes["djust.turn.kind"] == "event"
    assert turn.attributes["djust.turn.transport"] == "ws"
    assert turn.attributes["djust.view"] == f"{MOD}.TracedView"
    assert turn.attributes["djust.event"] == "bump"
    assert turn.attributes["djust.turn.outcome"] == "ok"
    names = {s.name for s in _children(otel, turn)}
    assert {"djust.handler", "djust.render", "djust.send"} <= names

    handler = next(s for s in _children(otel, turn) if s.name == "djust.handler")
    render = next(s for s in _children(otel, turn) if s.name == "djust.render")
    assert handler.attributes["djust.db.query_count"] == 1
    assert render.attributes["djust.db.query_count"] == 1
    assert "djust.diff" in {s.name for s in _children(otel, render)}
    # The app's own spans land under the phase that caused them.
    assert "app-work" in {s.name for s in _children(otel, handler)}


async def test_an_sse_event_is_split_too(otel):
    from asgiref.sync import sync_to_async

    page = await sync_to_async(open_live_page)("/traced/")
    live = await page.connect_sse(timeout=30)
    otel.clear()
    await live.send_event("bump")
    await live.close()
    turn = _named(otel, "djust.event TracedView.bump")
    assert turn.attributes["djust.turn.transport"] == "sse"
    assert {"djust.handler", "djust.render", "djust.send"} <= {
        s.name for s in _children(otel, turn)
    }


async def test_an_async_handler_is_a_handler_phase_too(otel):
    live = await _live()
    otel.clear()
    await live.send_event("abump")
    await live.disconnect()
    turn = _named(otel, "djust.event TracedView.abump")
    assert "djust.handler" in {s.name for s in _children(otel, turn)}


async def test_a_failed_handler_is_an_error_without_the_message(otel):
    live = await _live()
    otel.clear()
    await live.send_event("boom")
    await live.disconnect()

    turn = _named(otel, "djust.event TracedView.boom")
    assert turn.attributes["djust.turn.outcome"] == "error"
    assert turn.attributes["error.type"] == "ValueError"
    assert turn.status.status_code is otel_trace.StatusCode.ERROR
    exported = "".join(s.to_json() for s in otel.get_finished_spans())
    assert SECRET not in exported


async def test_a_denied_handler_is_refused_not_an_error(otel):
    live = await _live()
    otel.clear()
    await live.send_event("forbid")
    await live.disconnect()
    turn = _named(otel, "djust.event TracedView.forbid")
    assert turn.attributes["djust.turn.outcome"] == "refused"
    assert turn.status.status_code is not otel_trace.StatusCode.ERROR


async def test_an_unknown_event_name_and_params_never_leave_the_process(otel):
    live = await _live()
    otel.clear()
    await live.send_event("no_such_" + "handler", {"x": SECRET})
    await live.send_event("bump", {"note": SECRET})
    await live.disconnect()
    exported = "".join(s.to_json() for s in otel.get_finished_spans())
    assert "djust.event TracedView.bump" in exported
    assert "no_such_handler" not in exported
    assert SECRET not in exported
    assert "no_such_handler" not in str(_points())


async def test_background_work_is_its_own_trace_linked_to_the_event(otel):
    live = await _live()
    otel.clear()
    await live.send_event("work")
    await _until(lambda: any(s.name == "djust.async TracedView" for s in _roots(otel)))
    await live.disconnect()

    event = _named(otel, "djust.event TracedView.work")
    start = next(s for s in _roots(otel) if s.name == "djust.async TracedView")
    assert start.context.trace_id != event.context.trace_id
    assert [link.context.trace_id for link in start.links] == [event.context.trace_id]


def _roots(exporter):
    return [s for s in _spans(exporter) if s.parent is None]


async def test_a_socket_turn_links_to_the_connections_span(otel):
    with PROVIDERS["tracer"].get_tracer("server").start_as_current_span("connection") as around:
        await run_turn(Turn("event", "ws"), _nothing)
        await run_turn(Turn("event", "http"), _nothing)
    socket, http = _spans(otel)
    assert socket.parent is None
    assert socket.links[0].context.span_id == around.get_span_context().span_id
    assert http.parent.span_id == around.get_span_context().span_id


async def _nothing(turn):
    return None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

_ENTRY = re.compile(r"^(\w+);dur=\d+\.\d\d(;desc=\"[^\"]*\")?$")


def _server_timing(response):
    entries = response["Server-Timing"].split(", ")
    # The database entry's description holds a comma of its own.
    joined = re.findall(r'\w+;dur=[\d.]+(?:;desc="[^"]*")?', response["Server-Timing"])
    assert all(_ENTRY.match(entry) for entry in joined), entries
    return [entry.split(";")[0] for entry in joined]


@pytest.mark.parametrize("middleware", [[], [f"{MOD}.pass_through"]])
def test_a_page_load_has_a_server_timing_header(otel, middleware):
    with override_settings(DEBUG=True, LIVEVIEW_MIDDLEWARE=middleware):
        response = Client().get("/traced/")
    assert response.status_code == 200
    names = _server_timing(response)
    assert {"mount", "render", "diff", "db", "total"} <= set(names)
    assert len(names) == len(set(names))  # one trace, not one per layer
    assert len([s for s in _spans(otel) if s.name == "djust.mount TracedView"]) == 1


def test_an_http_event_is_traced_under_its_handler_name(otel):
    client = Client()
    with override_settings(DEBUG=True):
        client.get("/traced/")
        otel.clear()
        response = client.post(
            "/traced/",
            data=json.dumps({"event": "bump", "params": {"note": SECRET}}),
            content_type="application/json",
            headers={"X-Djust-Event": "bump"},
        )
    turn = _named(otel, "djust.event TracedView.bump")
    assert turn.attributes["djust.turn.transport"] == "http"
    assert "handler" in _server_timing(response)


def test_an_api_call_is_traced(otel):
    reset_registry()
    register_api_view("traced", TracedView)
    from djust.api.dispatch import dispatch_api
    from django.contrib.auth import get_user_model
    from django.contrib.sessions.backends.db import SessionStore
    from django.test import RequestFactory

    request = RequestFactory().post("/", data="{}", content_type="application/json")
    request.user = get_user_model().objects.create_user("api-tracer", password="x")
    request.session = SessionStore()
    request._dont_enforce_csrf_checks = True
    response = dispatch_api(request, "traced", "bump")
    reset_registry()
    assert response.status_code == 200, response.content
    turn = _named(otel, "djust.event TracedView.bump")
    assert turn.attributes["djust.turn.transport"] == "api"


def test_production_clients_get_no_server_timing():
    with override_settings(DEBUG=False):
        assert "Server-Timing" not in Client().get("/traced/")
    with override_settings(DEBUG=False, DJUST_EXPOSE_TIMING=True):
        assert "Server-Timing" in Client().get("/traced/")


def test_an_existing_server_timing_header_is_kept():
    from django.http import HttpResponse

    response = HttpResponse()
    response["Server-Timing"] = "cdn;dur=1"
    with override_settings(DEBUG=True):
        tracing.add_server_timing(response, tracing.TurnTrace())
    assert response["Server-Timing"].startswith("cdn;dur=1, db;dur=0.00")


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #


async def test_histograms_have_bounded_labels_and_second_buckets(otel):
    live = await _live()
    await live.send_event("bump")
    await live.disconnect()
    points = _points()
    assert set(points) == {
        "djust.turn.duration",
        "djust.turn.phase.duration",
        "djust.turn.db.queries",
    }
    event = next(
        p for p in points["djust.turn.duration"] if p.attributes.get("djust.event") == "bump"
    )
    assert event.attributes["djust.turn.outcome"] == "ok"
    assert max(event.explicit_bounds) == 10.0  # seconds
    phases = {p.attributes["djust.phase"] for p in points["djust.turn.phase.duration"]}
    assert {"handler", "render", "diff", "send", "mount"} <= phases


async def test_the_turn_timings_rows_carry_the_split_without_opentelemetry(monkeypatch):
    monkeypatch.setitem(tracing._bound, "api", None)
    live = await _live()
    await live.send_event("bump")
    await live.disconnect()
    row = next(
        r for r in timings.get_turn_timing_stats(kind="event") if r["view_class"] == "TracedView"
    )
    assert row["count"] == row["traced_turns"] == 1
    assert {"handler", "render", "diff", "send"} <= set(row["phases_avg_ms"])
    assert row["db_avg_queries"] >= 2


def test_nested_phases_are_not_counted_twice(monkeypatch):
    monkeypatch.setitem(tracing._bound, "api", None)
    clock = iter([0.0, 1.0, 3.0, 10.0])
    monkeypatch.setattr(tracing.time, "perf_counter", lambda: next(clock))
    trace = tracing.TurnTrace()
    token = tracing._trace.set(trace)
    try:
        with tracing.phase("event"):  # 0..10 s
            with tracing.phase("render"):  # 1..3 s
                tracing.record_diff({"parse_ms": 200.0, "diff_ms": 300.0})
    finally:
        tracing._trace.reset(token)
    assert trace.phases == {"diff": 500.0, "render": 1500.0, "handler": 8000.0}


async def test_a_refused_turn_and_an_answered_error(otel):
    with override_settings(LIVEVIEW_MIDDLEWARE=[f"{MOD}.refuse_all"]):
        await run_turn(Turn("event", "ws"), _nothing)
    assert _spans(otel)[-1].attributes["djust.turn.outcome"] == "refused"

    class Port:
        async def turn_failed(self, turn, exc):
            return True

    async def fails(turn):
        raise RuntimeError(SECRET)

    await run_turn(Turn("event", "ws", port=Port()), fails)
    assert _spans(otel)[-1].attributes["error.type"] == "RuntimeError"


async def test_a_cancelled_turn_is_not_an_error(otel):
    async def cancelled(turn):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_turn(Turn("event", "ws"), cancelled)
    assert _spans(otel)[-1].attributes["djust.turn.outcome"] == "cancelled"


async def test_work_that_outlives_the_turn_does_not_write_to_it(monkeypatch):
    monkeypatch.setitem(tracing._bound, "api", None)
    late = []

    async def later():
        await asyncio.sleep(0)
        late.append(tracing.recording())

    async def body(turn):
        late.append(tracing.recording())
        late.append(asyncio.ensure_future(later()))

    await run_turn(Turn("event", "ws"), body)
    await late[1]
    assert (late[0], late[2]) == (True, False)


# --------------------------------------------------------------------------- #
# Off, and coexisting with the rest
# --------------------------------------------------------------------------- #


def test_off_by_default_and_records_nothing(otel):
    with override_settings(DJUST_CONFIG={}, DEBUG=True):
        assert not tracing.enabled()
        response = Client().get("/traced/")
    assert "Server-Timing" not in response
    assert otel.get_finished_spans() == ()
    assert timings.get_turn_timing_stats() == []


def test_off_leaves_a_step_unwrapped():
    def fn():
        return None

    assert tracing.traced("event", fn) is fn


def test_tracing_does_not_turn_off_the_snapshot_reuse():
    """What a ``LIVEVIEW_MIDDLEWARE`` tracer would do (``_snapshot_reuse._eligible``)."""
    assert tracing.enabled()
    assert not turns.app_chain_configured()


def test_the_query_timer_stays_behind_the_write_recorder():
    connection.ensure_connection()
    _held_rows.install(connection)
    if tracing._time_query in connection.execute_wrappers:
        connection.execute_wrappers.remove(tracing._time_query)
    tracing.install_query_timer(connection)
    tracing.install_query_timer(connection)
    assert connection.execute_wrappers[0] is _held_rows._recorder
    assert connection.execute_wrappers.count(tracing._time_query) == 1


def test_importing_djust_does_not_import_opentelemetry():
    code = "import sys, djust.turns; sys.exit('opentelemetry' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_a_missing_opentelemetry_is_not_an_error(monkeypatch):
    monkeypatch.delitem(tracing._bound, "api")
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    assert tracing._otel() is None
    assert Client().get("/traced/").status_code == 200


# --------------------------------------------------------------------------- #
# Broken telemetry
# --------------------------------------------------------------------------- #


class _Broken:
    """An OpenTelemetry object of which the named methods raise."""

    def __init__(self, inner, *broken):
        self._inner, self._broken = inner, broken

    def __getattr__(self, name):
        if name in self._broken:
            return self._raise
        return getattr(self._inner, name)

    def _raise(self, *args, **kwargs):
        raise RuntimeError(SECRET)


class _TracerOfBrokenSpans:
    def __init__(self, inner, *broken):
        self._inner, self._broken = inner, broken

    def start_span(self, *args, **kwargs):
        return _Broken(self._inner.start_span(*args, **kwargs), *self._broken)


@pytest.fixture(params=["start", "attributes", "end", "histogram"])
def broken_otel(request, otel, monkeypatch):
    api = tracing._bound["api"]
    if request.param == "start":
        monkeypatch.setattr(api, "tracer", _Broken(api.tracer, "start_span"))
    elif request.param == "histogram":
        for name in ("turn_duration", "phase_duration", "turn_queries"):
            monkeypatch.setattr(api, name, _Broken(getattr(api, name), "record"))
    else:
        methods = ("end",) if request.param == "end" else ("set_attribute", "update_name")
        monkeypatch.setattr(api, "tracer", _TracerOfBrokenSpans(api.tracer, *methods))
    tracing._warn_once.cache_clear()
    yield request.param
    # The context is clean whatever failed.
    assert not otel_trace.get_current_span().get_span_context().is_valid


async def test_broken_telemetry_does_not_change_a_socket_turn(broken_otel, caplog):
    live = await _live()
    assert "n=1" in json.dumps(await live.send_event("create"))
    assert "n=2" in json.dumps(await live.send_event("bump"))
    await live.disconnect()
    assert "error" not in {frame["type"] for frame in live.frames}
    warnings = [r.getMessage() for r in caplog.records if "OpenTelemetry raised" in r.getMessage()]
    assert warnings and len(warnings) == len(set(warnings))
    assert SECRET not in "".join(warnings)


def test_broken_telemetry_does_not_change_an_http_turn(broken_otel):
    client = Client()
    assert client.get("/traced/").status_code == 200
    done = _post(client, "create")
    assert done.status_code == 200
    assert Group.objects.filter(name="created").count() == 1
    assert _post(client, "locked").status_code == 403


def _post(client, event):
    return client.post(
        "/traced/", data=json.dumps({"event": event, "params": {}}), content_type="application/json"
    )


@pytest.mark.parametrize("middleware", [[], [f"{MOD}.pass_through"]])
def test_a_denial_answered_over_http_is_refused(otel, middleware):
    client = Client()
    client.get("/traced/")
    otel.clear()
    with override_settings(LIVEVIEW_MIDDLEWARE=middleware):
        assert _post(client, "locked").status_code == 403
    (turn,) = [s for s in _spans(otel) if s.name.startswith("djust.event")]
    assert turn.attributes["djust.turn.outcome"] == "refused"


def test_a_late_phase_does_not_disturb_a_reader():
    trace = tracing.TurnTrace()
    trace.add("handler", 1.0)
    for _name in trace.phases:
        trace.add("late", 1.0)
    assert trace.phases == {"handler": 1.0, "late": 1.0}
