"""The MCP Python SDK's server names, from version 1 or 2 of the ``mcp`` package.

Version 2 renamed ``FastMCP`` to ``MCPServer`` and moved it from
``mcp.server.fastmcp`` to ``mcp.server.mcpserver``. What djust calls on the
server (``tool()``, ``add_tool()``, ``resource()``, ``run()``) is the same.
"""

from __future__ import annotations

from importlib import import_module
from importlib.util import find_spec
from typing import Any, NamedTuple


class SDK(NamedTuple):
    """The classes djust uses, whatever the installed version calls them."""

    Server: Any
    Context: Any
    #: Its message reaches the client. Version 2 keeps the text of any other
    #: exception on the server.
    ToolError: Any


def load_sdk() -> SDK:
    """The installed SDK's classes. Raises ``ImportError`` without ``mcp``."""
    # Asked, not tried: an error inside version 2 must not read as version 1.
    if find_spec("mcp.server.mcpserver") is not None:
        module = import_module("mcp.server.mcpserver")
        server = module.MCPServer
    else:
        module = import_module("mcp.server.fastmcp")
        server = module.FastMCP
    errors = import_module(module.__name__ + ".exceptions")
    return SDK(server, module.Context, errors.ToolError)
