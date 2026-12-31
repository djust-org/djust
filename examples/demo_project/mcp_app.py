"""The demo project's counter page as an MCP App (experimental).

An MCP client that supports MCP Apps shows the live page in the chat; any
other gets its text. The view is the one served at ``/demos/counter/``,
unchanged. To add it to a client, run it over stdio, for example::

    claude mcp add djust-counter -- python examples/demo_project/mcp_app.py

It needs ``pip install 'mcp[cli]>=2'`` and the demo's database
(``python manage.py migrate``).
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from mcp.server.mcpserver import MCPServer  # noqa: E402

from djust.mcp.apps import add_live_view  # noqa: E402

server = MCPServer("djust-demo")
add_live_view(
    server,
    "demo_app.views.CounterView",
    name="show_counter",
    title="Counter",
    description="Show a live counter the user can change.",
    stylesheets=["css/theme.css"],
)

if __name__ == "__main__":
    server.run()
