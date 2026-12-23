- **Tracing and metrics for every turn.** `LIVEVIEW_CONFIG = {"tracing": True}`
  times each turn on every transport and splits it into handler, render, diff, send
  and the other steps, with the database time and query count. With
  `opentelemetry-api` installed (`pip install "djust[otel]"`) each turn is a span with
  a child span per phase, and three histograms are recorded. HTTP answers carry a
  `Server-Timing` header under `DEBUG` or `DJUST_EXPOSE_TIMING`, and the
  `turn_timings` observability endpoint shows the average split. No parameters, SQL,
  users or exception messages are exported. Off by default. See the
  [tracing guide](docs/website/guides/tracing.md).
