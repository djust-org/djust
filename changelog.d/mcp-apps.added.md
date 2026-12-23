- **A LiveView can be shown inside an AI chat, as an MCP App (experimental).**
  `djust.mcp.apps.add_live_view(server, MyView, name=..., description=...)`
  adds a tool to a `FastMCP` server that shows the live view in clients that
  support MCP Apps, and returns its text to the others. The view, its handlers
  and its template are unchanged. The chat client's sandbox allows no
  WebSocket, so the client's frames travel as MCP tool calls to a consumer in
  the MCP server's process. No uploads or navigation yet. See
  `docs/website/guides/mcp-apps.md`; 21 cases in
  `python/djust/tests/test_mcp_apps.py`, 10 in
  `tests/js/mcp-app-bridge.test.js`, and a Chromium run in
  `tests/playwright/test_mcp_app.py`.
