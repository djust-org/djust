---
title: "Tracing and Metrics"
slug: tracing
section: guides
order: 12.96
level: advanced
description: "See where each LiveView turn spends its time: OpenTelemetry spans and histograms, a Server-Timing header, and a per-phase split in development"
---

# Tracing and Metrics

djust can time every [turn](turn-middleware.md) (a mount, an event, a push, a
background result) on every transport, and split it into the parts that cost
something: your handler, the render, the diff, the send, and the database.

## Turn it on

```python
# settings.py
LIVEVIEW_CONFIG = {"tracing": True}
```

It is off by default. On its own this feeds the `Server-Timing` header and the
development endpoint below. For OpenTelemetry, also install the extra:

```bash
pip install "djust[otel]"
```

## OpenTelemetry

djust uses only the OpenTelemetry **API**. Your project sets up the SDK and an
exporter, as for any other library:

```python
# myproject/telemetry.py, imported from asgi.py
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)
metrics.set_meter_provider(
    MeterProvider(metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
)
```

### Spans

One click on a counter looks like this:

```
djust.event CounterView.increment
├── djust.auth
├── djust.handler
├── djust.render
│   └── djust.diff
└── djust.send
```

| Span | Covers |
|---|---|
| `djust.<kind> <View>.<handler>` | The whole turn, your turn middleware included. `<kind>` is a [turn kind](turn-middleware.md#the-turn-object) |
| `djust.handler` | The event handler |
| `djust.mount`, `djust.handle_params`, `djust.hook`, `djust.async`, `djust.tick`, `djust.auth`, `djust.lifecycle`, `djust.state_store` | The [step](turn-middleware.md#a-transaction-per-sync-step-sync_turn_wrapper) of that name |
| `djust.render` | `get_context_data()`, reading the rows the template uses, and the template |
| `djust.diff` | Parsing the new HTML and comparing it with the old. Its position inside the render is approximate |
| `djust.send` | Encoding the frame and handing it to the socket or SSE stream. HTTP answers have none |

A phase's span is the current span while it runs. If you use OpenTelemetry's
instrumentation for psycopg, Redis or an HTTP client, each of those spans appears
under the phase that caused it. djust makes no span per query: it puts
`djust.db.query_count` and `djust.db.duration_ms` on the phase and on the turn.

Turns on a socket each start their own trace. A socket stays open as long as the
tab does, so one trace per connection would never finish. If your ASGI server is
instrumented, the turn links to the connection's span. Background work
(`start_async`, `@background`) also starts its own trace and links to the event
that queued it. A page load, an HTTP fallback event and an API call are children of
the request's span.

### Metrics

| Histogram | Unit | Attributes |
|---|---|---|
| `djust.turn.duration` | s | kind, transport, view, event, outcome |
| `djust.turn.phase.duration` | s | kind, transport, view, phase |
| `djust.turn.db.queries` | queries | kind, transport, view, event |

A phase's duration leaves out the phases nested in it, so the phases of a turn add up
without counting anything twice. The outcome is one of:

- `refused`: `PermissionDenied` or `Http404` was raised, middleware refused the turn, or
  an HTTP turn answered 401, 403 or 404
- `error`: another exception was raised
- `cancelled`: the client left before the turn ended
- `ok`: anything else

Some denials raise nothing and count as `ok`: a redirect to the login page, an event the
view does not have, and a WebSocket or SSE event that djust answers with an error message.
Do not use the outcome as an audit log of denied requests.

If a sampler, span processor or instrument raises, the turn goes on without it and djust
logs one warning.

### What is never exported

Event parameters, SQL, session ids, users and exception messages. An error is
reported by its class name (`error.type`). The event name appears only once a
handler ran for it, so a client that sends invented names cannot create spans or
metric series with them.

## `Server-Timing`

Page loads, HTTP fallback events and API calls answer with the same split, which
browsers show in the **Timing** tab of a request:

```
Server-Timing: auth;dur=0.05, mount;dur=1.90, diff;dur=0.31, render;dur=4.12, db;dur=1.20;desc="3 queries, inside the other phases", total;dur=7.80
```

The database time is already inside the other numbers, as the description says.

The header is sent only under `DEBUG`, or with `DJUST_EXPOSE_TIMING = True`.
Timing tells an attacker which code path a request took, so keep it off for the
public in production. A WebSocket or SSE turn has no response header: use the spans
or the endpoint below.

## In development, without OpenTelemetry

`/_djust/observability/turn_timings/` has one row per turn kind and view. With
tracing on, each row also has `phases_avg_ms`, `db_avg_ms` and `db_avg_queries`,
averaged over the `traced_turns` since the server started.

## What it costs

On a small WebSocket event of about 5 ms, tracing alone made no difference we could
measure. Exporting spans and metrics to an in-memory OpenTelemetry SDK added
roughly half a millisecond. Sampling in your SDK lowers that.

## See also

- [Turn middleware](turn-middleware.md): your own code around every turn
- [Deployment](deployment.md)
