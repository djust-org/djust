"""Per-turn tracing and metrics: OpenTelemetry spans, histograms, ``Server-Timing``.

``LIVEVIEW_CONFIG["tracing"] = True`` turns it on (default ``False``: a turn then
pays one config read and each sync step one context-variable read). While on, every
turn (``djust.turns``) is timed and split into phases:

=================  =========================================================
``handler``        the event handler
``mount`` ...      any other step of ``djust.sync_turn`` under its own name
                   (``handle_params``, ``hook``, ``async``, ``tick``,
                   ``auth``, ``lifecycle``, ``state_store``)
``render``         context, state sync and the template, without ``diff``
``diff``           parsing the rendered HTML and diffing it (Rust)
``send``           encoding the frame and handing it to the transport
=================  =========================================================

Database time is counted beside the phases, not as one of them: queries run
*inside* the handler or the render, so their time is already in those numbers.

What is recorded goes to three places:

* OpenTelemetry, when ``opentelemetry-api`` is installed (``djust[otel]``): one
  span per turn with a child span per phase, and three histograms. The phase span
  is current while the phase runs, so the spans of the app's own instrumentation
  (psycopg, redis, an HTTP client) land under the phase that caused them.
* The ``Server-Timing`` header of HTTP answers, where timing may be shown to the
  client (``DEBUG`` or ``DJUST_EXPOSE_TIMING``; #654).
* The ``turn_timings`` observability endpoint, as a per-phase split.

Tracing is built into ``run_turn`` rather than shipped as a ``LIVEVIEW_MIDDLEWARE``
entry because a configured middleware changes what a turn does: it turns off the
event-snapshot reuse (``_snapshot_reuse``) and routes HTTP requests through the
event loop. A tracer that slowed what it measures would report the wrong numbers.

**Nothing recorded carries application values.** No params, SQL, session id, user
or exception message: an exception is reported by its class name only (ADR-038).
The event name a client sends is recorded only once a handler ran for it, so a
client cannot create unbounded span names or metric series.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from .timings import record_turn_phases, record_turn_timing

logger = logging.getLogger(__name__)

__all__ = [
    "TurnTrace",
    "add_server_timing",
    "current_trace",
    "enabled",
    "phase",
    "record_diff",
    "recording",
    "run_http",
    "traced",
    "turn_scope",
]

_T = TypeVar("_T")

#: ``sync_turn`` steps whose phase has another name.
_PHASE_OF_STEP = {"event": "handler"}

#: Seconds. OpenTelemetry's default buckets are meant for milliseconds: with them
#: every turn would fall into the first bucket.
_DURATION_BUCKETS = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
_QUERY_BUCKETS = (0, 1, 2, 5, 10, 20, 50, 100, 200, 500)

#: Turns a client asked for. Without a parent they are entry points of the service.
_CLIENT_KINDS = frozenset({"mount", "reconnect", "event", "params"})


class TurnTrace:
    """What one turn has recorded so far.

    Deliberately holds no reference to the turn, view or request: a task or thread
    the turn starts keeps a copy of its context, this object included (#3116).
    """

    __slots__ = (
        "open",
        "request_id",
        "event",
        "phases",
        "query_ms",
        "query_count",
        "error",
        "refused",
        "cancelled",
        "total_ms",
        "span",
    )

    def __init__(self, request: Any = None) -> None:
        self.open = True
        self.request_id = id(request) if request is not None else None
        #: The handler's name, once one ran (never the name a client sent).
        self.event: Optional[str] = None
        #: Milliseconds by phase, each without the phases nested in it.
        self.phases: Dict[str, float] = {}
        self.query_ms = 0.0
        self.query_count = 0
        #: Class name of the exception a phase or the turn raised.
        self.error: Optional[str] = None
        self.refused = False
        self.cancelled = False
        self.total_ms = 0.0
        self.span: Any = None

    @property
    def outcome(self) -> str:
        if self.error is not None:
            return "error"
        if self.cancelled:
            return "cancelled"
        return "refused" if self.refused else "ok"

    def add(self, name: str, ms: float) -> None:
        self.phases[name] = self.phases.get(name, 0.0) + ms

    def failed(self, exc_type: Any) -> Optional[str]:
        """Note an exception; return its class name when it is an error.

        A denial is an answer, and a cancelled turn (the client left) is neither.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from ..components._interactive import EventRefused

        if issubclass(exc_type, (PermissionDenied, Http404, EventRefused)):
            self.refused = True
            return None
        if issubclass(exc_type, (asyncio.CancelledError, GeneratorExit)):
            self.cancelled = True
            return None
        name: str = exc_type.__name__
        if self.error is None:
            self.error = name
        return name

    def server_timing(self) -> str:
        """The ``Server-Timing`` header value."""
        parts = ["%s;dur=%.2f" % (name, ms) for name, ms in self.phases.items()]
        parts.append(
            'db;dur=%.2f;desc="%d %s, inside the other phases"'
            % (self.query_ms, self.query_count, "query" if self.query_count == 1 else "queries")
        )
        parts.append("total;dur=%.2f" % self.total_ms)
        return ", ".join(parts)


_trace: contextvars.ContextVar[Optional[TurnTrace]] = contextvars.ContextVar(
    "djust_turn_trace", default=None
)
_phase: contextvars.ContextVar[Optional["_Phase"]] = contextvars.ContextVar(
    "djust_trace_phase", default=None
)


def enabled() -> bool:
    """Whether ``LIVEVIEW_CONFIG["tracing"]`` is on."""
    from ..config import config

    return bool(config.get("tracing"))


def current_trace() -> Optional[TurnTrace]:
    """The trace of the turn running now, or ``None``."""
    trace = _trace.get()
    return trace if trace is not None and trace.open else None


def recording() -> bool:
    """Whether a turn is being traced in this context (one context-variable read)."""
    return current_trace() is not None


# --------------------------------------------------------------------------- #
# OpenTelemetry (optional)
# --------------------------------------------------------------------------- #


class _Otel:
    """The OpenTelemetry API objects djust uses, bound once."""

    def __init__(self, tracer_provider: Any = None, meter_provider: Any = None) -> None:
        from opentelemetry import context, metrics, trace

        from .. import __version__

        self.context = context
        self.trace = trace
        self.tracer = trace.get_tracer("djust", __version__, tracer_provider)
        meter = metrics.get_meter("djust", __version__, meter_provider)
        self.turn_duration = meter.create_histogram(
            "djust.turn.duration",
            unit="s",
            description="Duration of a LiveView turn",
            explicit_bucket_boundaries_advisory=_DURATION_BUCKETS,
        )
        self.phase_duration = meter.create_histogram(
            "djust.turn.phase.duration",
            unit="s",
            description="Time a LiveView turn spent in one phase, nested phases excluded",
            explicit_bucket_boundaries_advisory=_DURATION_BUCKETS,
        )
        self.turn_queries = meter.create_histogram(
            "djust.turn.db.queries",
            unit="{query}",
            description="Database queries a LiveView turn ran",
            explicit_bucket_boundaries_advisory=_QUERY_BUCKETS,
        )

    def start(self, name: str, **kwargs: Any) -> Tuple[Any, Any]:
        """Start a span and make it current: ``(span, token)``."""
        span = self.tracer.start_span(name, **kwargs)
        return span, self.context.attach(self.trace.set_span_in_context(span))

    def finish(self, span: Any, token: Any, error: Optional[str]) -> None:
        self.context.detach(token)
        if error is not None:
            span.set_attribute("error.type", error)
            # No description: an exception's message can carry view state.
            span.set_status(self.trace.StatusCode.ERROR)
        span.end()


#: ``False`` = not tried yet; ``None`` = opentelemetry-api is not installed.
_otel_cache: Any = False


def _otel() -> Optional[_Otel]:
    global _otel_cache
    bound = _otel_cache
    if bound is False:
        try:
            bound = _Otel()
        except ImportError:
            logger.debug("opentelemetry-api is not installed: no spans or metrics are exported")
            bound = None
        except Exception:  # noqa: BLE001 - tracing must never break a turn
            logger.warning("OpenTelemetry could not be set up; djust exports no spans")
            bound = None
        _otel_cache = bound
    return bound


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #


def _time_query(execute: Any, sql: Any, params: Any, many: Any, context: Any) -> Any:
    """Django ``execute_wrapper``: count the statement on the running turn."""
    trace = current_trace()
    if trace is None:
        return execute(sql, params, many, context)
    started = time.perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        ms = (time.perf_counter() - started) * 1000.0
        trace.query_ms += ms
        trace.query_count += 1
        running = _phase.get()
        if running is not None:
            running.query_ms += ms
            running.query_count += 1


def install_query_timer(connection: Any, **_kwargs: Any) -> None:
    """Put the query timer on ``connection`` (the ``connection_created`` receiver).

    Near the front of the list: Django's ``execute_wrapper()`` pops the LAST
    wrapper on exit, so one appended while an application's wrapper is active
    would be removed in its place. Behind ``_held_rows``'s recorder, which
    must stay the outermost.
    """
    wrappers = getattr(connection, "execute_wrappers", None)
    if not isinstance(wrappers, list) or _time_query in wrappers:
        return
    from .._held_rows import _recorder

    wrappers.insert(1 if wrappers and wrappers[0] is _recorder else 0, _time_query)


_thread = threading.local()


def _time_this_threads_queries() -> None:
    """Install the timer on the connections this thread already has open.

    Once per thread: the ones it opens later get it from the receiver, which is
    connected before any phase runs.
    """
    if getattr(_thread, "installed", False):
        return
    from django.db import connections

    for connection in connections.all(initialized_only=True):
        install_query_timer(connection)
    _thread.installed = True


_receiver_connected = False


def _connect_receiver() -> None:
    """Time the connections opened from now on (once per process: at startup when
    tracing is on, else at the first traced turn)."""
    global _receiver_connected
    if not _receiver_connected:
        from django.db.backends.signals import connection_created

        connection_created.connect(install_query_timer, dispatch_uid="djust_trace_query_timer")
        _receiver_connected = True


def install_at_startup() -> None:
    """Called from ``DjustConfig.ready()``."""
    if enabled():
        _connect_receiver()
        _time_this_threads_queries()


# --------------------------------------------------------------------------- #
# Phases
# --------------------------------------------------------------------------- #


class _Phase:
    """One phase of a traced turn (a context manager; never suppresses)."""

    __slots__ = (
        "name",
        "trace",
        "nested_ms",
        "query_ms",
        "query_count",
        "_started",
        "_token",
        "_span",
        "_span_token",
        "_otel",
    )

    def __init__(self, name: str, trace: TurnTrace) -> None:
        self.name = name
        self.trace = trace
        self.nested_ms = 0.0
        self.query_ms = 0.0
        self.query_count = 0

    def __enter__(self) -> "_Phase":
        _time_this_threads_queries()
        self._otel = _otel()
        if self._otel is not None:
            self._span, self._span_token = self._otel.start("djust." + self.name)
        self._token = _phase.set(self)
        self._started = time.perf_counter()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        elapsed = (time.perf_counter() - self._started) * 1000.0
        _phase.reset(self._token)
        outer = _phase.get()
        if outer is not None and outer.trace is self.trace:
            outer.nested_ms += elapsed
        trace = self.trace
        error = trace.failed(exc_type) if exc_type is not None else None
        if trace.open:
            trace.add(self.name, max(0.0, elapsed - self.nested_ms))
        if self._otel is not None:
            if self.query_count:
                self._span.set_attribute("djust.db.query_count", self.query_count)
                self._span.set_attribute("djust.db.duration_ms", round(self.query_ms, 3))
            self._otel.finish(self._span, self._span_token, error)


class _Untraced:
    """The phase of a turn that is not traced."""

    __slots__ = ()

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> None:
        return None


_UNTRACED = _Untraced()


def phase(step: str, fn: Any = None) -> Any:
    """A context manager timing ``step`` as a phase of the running turn.

    ``fn`` is the callable about to run: an event handler's own name becomes the
    turn's event name. A no-op while no turn is traced.
    """
    trace = current_trace()
    if trace is None:
        return _UNTRACED
    if step == "event" and trace.event is None:
        name = getattr(fn, "__name__", None)
        if isinstance(name, str):
            trace.event = name
    return _Phase(_PHASE_OF_STEP.get(step, step), trace)


def traced(step: str, fn: Callable[..., _T]) -> Callable[..., _T]:
    """``fn`` timed as a phase, or ``fn`` itself while no turn is traced."""
    if not recording():
        return fn

    @functools.wraps(fn)
    def timed(*args: Any, **kwargs: Any) -> _T:
        with phase(step, fn):
            return fn(*args, **kwargs)

    return timed


def record_diff(timing: Any) -> None:
    """Split the diff out of the running render phase.

    ``timing`` is Rust's ``get_render_timing()``, read right after the render: the
    template, the diff and the patch encoding are one call into Rust, so the
    diff is known only afterwards.
    """
    trace = current_trace()
    if trace is None or not timing:
        return
    parse_ms = float(timing.get("parse_ms", 0.0))
    ms = parse_ms + float(timing.get("diff_ms", 0.0))
    trace.add("diff", ms)
    running = _phase.get()
    if running is not None and running.trace is trace:
        running.nested_ms += ms
    otel = _otel()
    if otel is not None:
        end = time.time_ns() - int(float(timing.get("serialize_ms", 0.0)) * 1e6)
        span = otel.tracer.start_span(
            "djust.diff",
            start_time=end - int(ms * 1e6),
            attributes={"djust.diff.parse_ms": round(parse_ms, 3)},
        )
        span.end(end_time=end)


# --------------------------------------------------------------------------- #
# Turns
# --------------------------------------------------------------------------- #


class _TurnScope:
    """Trace one turn (a context manager; never suppresses)."""

    __slots__ = ("turn", "trace", "record_total", "_token", "_phase_token", "_otel", "_span_token")

    def __init__(self, turn: Any, record_total: bool) -> None:
        self.turn = turn
        self.trace = TurnTrace(turn.request)
        self.record_total = record_total

    def __enter__(self) -> TurnTrace:
        _connect_receiver()
        self._otel = _otel()
        if self._otel is not None:
            self._start_span(self._otel)
        # A nested turn's phases are its own, not part of the phase it runs in.
        self._phase_token = _phase.set(None)
        self._token = _trace.set(self.trace)
        return self.trace

    def _start_span(self, otel: _Otel) -> None:
        """Start the turn's span: a child, or the root of its own trace.

        A page load, an HTTP event and a turn nested in another belong to what
        is running now. A socket turn does not: the current span there, if any, is
        the connection's (it lasts as long as the tab is open) or, for background
        work, that of the turn that queued it (over before the work is). Those
        turns start a trace and link to that span.
        """
        turn = self.turn
        background = turn.kind == "async" and turn.source == "start"
        nested = recording() and not background
        kwargs: Dict[str, Any] = {}
        if turn.transport in ("ws", "sse") and not nested:
            around = otel.trace.get_current_span().get_span_context()
            links: List[Any] = [otel.trace.Link(around)] if around.is_valid else []
            kwargs = {"context": otel.context.Context(), "links": links}
            if turn.kind in _CLIENT_KINDS:
                kwargs["kind"] = otel.trace.SpanKind.SERVER
        attributes = {
            "djust.turn.kind": turn.kind,
            "djust.turn.transport": turn.transport,
        }
        if turn.source:
            attributes["djust.turn.source"] = turn.source
        view = _view_path(turn.view_class)
        if view:
            attributes["djust.view"] = view
        self.trace.span, self._span_token = otel.start(
            self._span_name(), attributes=attributes, **kwargs
        )

    def _span_name(self) -> str:
        view_class = self.turn.view_class
        name = "djust.%s" % self.turn.kind
        if view_class is not None:
            name += " " + view_class.__name__
            if self.trace.event is not None:
                name += "." + self.trace.event
        return name

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        trace, turn = self.trace, self.turn
        trace.total_ms = (time.perf_counter() - turn.started) * 1000.0
        if exc_type is not None:
            trace.failed(exc_type)
        trace.open = False
        _trace.reset(self._token)
        _phase.reset(self._phase_token)
        if self._otel is not None:
            self._export(self._otel)
        view = turn.view_class.__name__ if turn.view_class is not None else ""
        key = (turn.kind, turn.source, turn.transport, view)
        if self.record_total:
            record_turn_timing(*key, trace.total_ms)
        record_turn_phases(*key, trace.phases, trace.query_ms, trace.query_count)

    def _export(self, otel: _Otel) -> None:
        turn, trace, span = self.turn, self.trace, self.trace.span
        view = _view_path(turn.view_class)
        if span.is_recording():
            # The view class of a mount and the handler are known only by now.
            span.update_name(self._span_name())
            if view:
                span.set_attribute("djust.view", view)
            if trace.event is not None:
                span.set_attribute("djust.event", trace.event)
            span.set_attribute("djust.turn.outcome", trace.outcome)
            span.set_attribute("djust.db.query_count", trace.query_count)
            span.set_attribute("djust.db.duration_ms", round(trace.query_ms, 3))
        otel.finish(span, self._span_token, trace.error)

        labels = {
            "djust.turn.kind": turn.kind,
            "djust.turn.transport": turn.transport,
            "djust.view": view,
        }
        phase_labels = dict(labels)
        if trace.event is not None:
            labels["djust.event"] = trace.event
        otel.turn_queries.record(trace.query_count, labels)
        otel.turn_duration.record(
            trace.total_ms / 1000.0, {**labels, "djust.turn.outcome": trace.outcome}
        )
        for name, ms in trace.phases.items():
            otel.phase_duration.record(ms / 1000.0, {**phase_labels, "djust.phase": name})


def _view_path(view_class: Optional[type]) -> str:
    if view_class is None:
        return ""
    return "%s.%s" % (view_class.__module__, view_class.__qualname__)


def turn_scope(turn: Any, *, record_total: bool = False) -> Optional[_TurnScope]:
    """The trace of ``turn`` as a context manager, or ``None`` while tracing is off.

    ``record_total`` also records the turn's duration for the ``turn_timings``
    endpoint, for a turn that does not go through ``djust.turns.run_turn``.
    """
    return _TurnScope(turn, record_total) if enabled() else None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def add_server_timing(response: Any, trace: Optional[TurnTrace]) -> None:
    """Add the ``Server-Timing`` header, where the client may see timing (#654)."""
    if trace is None or response is None:
        return
    from ..websocket import _should_expose_timing

    if not _should_expose_timing():
        return
    value = trace.server_timing()
    present = response.get("Server-Timing")
    response["Server-Timing"] = "%s, %s" % (present, value) if present else value


def run_http(request: Any, body: Callable[[], _T], **labels: Any) -> _T:
    """Run an HTTP turn that has no middleware chain around it, traced if tracing is on.

    ``labels`` are :class:`~djust.turns.Turn`'s. A request already inside its own
    traced turn (``get()`` under ``aget()``) is not traced a second time.
    """
    if not enabled():
        return body()
    running = current_trace()
    if running is not None and running.request_id == id(request):
        return body()
    from ..turns import Turn

    transport = labels.pop("transport", "http")
    kind = labels.pop("kind")
    scope = _TurnScope(Turn(kind, transport, request=request, **labels), record_total=True)
    with scope as trace:
        response = body()
    add_server_timing(response, trace)
    return response
