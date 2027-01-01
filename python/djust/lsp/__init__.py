"""djust Language Server Protocol (``djust lsp``) implementation (#4532).

Wraps djust's static directive registries, strict parameter contracts (ADR-036),
and template variable analysis to provide real-time diagnostics, Go-to-Definition,
autocomplete, hover documentation, and quick-fixes in VS Code, Cursor, Neovim,
Helix, and any LSP-capable editor.
"""

from .analyzer import analyze_document, code_actions, complete, goto_definition, hover
from .indexer import HandlerInfo, ParamInfo, StateFieldInfo, ViewInfo, WorkspaceIndex
from .server import DjustLanguageServer, run_stdio, run_tcp

__all__ = [
    "DjustLanguageServer",
    "HandlerInfo",
    "ParamInfo",
    "StateFieldInfo",
    "ViewInfo",
    "WorkspaceIndex",
    "analyze_document",
    "code_actions",
    "complete",
    "goto_definition",
    "hover",
    "run_stdio",
    "run_tcp",
]
