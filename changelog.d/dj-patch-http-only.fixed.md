- **`dj-patch` links and controls now work without a WebSocket or SSE connection.** In HTTP-only
  mode, or before the view had mounted, clicking one did nothing. It now loads the URL as an
  ordinary page, so `handle_params()` receives the same parameters.
