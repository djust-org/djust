"""LSP 3.17 JSON-RPC 2.0 server for ``djust lsp`` (#4532).

Supports ``--stdio`` (default, used by VS Code, Cursor, Neovim, Helix, Zed) and
``--tcp HOST:PORT`` with zero third-party dependencies.
"""

from __future__ import annotations

import logging
import socket
import sys
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Optional

from djust._internal.exposure.diagnostics import log_failure

from .analyzer import analyze_document, code_actions, complete, goto_definition, hover
from .indexer import WorkspaceIndex
from .protocol import (
    MalformedMessage,
    file_uri_to_path,
    path_to_file_uri,
    read_message,
    write_message,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "djust-lsp"


def _server_version() -> str:
    try:
        import djust

        return str(getattr(djust, "__version__", "unknown"))
    except Exception:
        return "unknown"


class DjustLanguageServer:
    """Stateful JSON-RPC 2.0 Language Server wrapping djust's static analyzers."""

    def __init__(
        self,
        workspace_root: Optional[Path] = None,
        *,
        send_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.index = WorkspaceIndex(workspace_root)
        self._send_fn = send_fn
        self._open_docs: Dict[str, str] = {}
        self._shutdown_requested = False
        self._should_exit = False
        if workspace_root is not None:
            self.index.scan_workspace(workspace_root)

    @property
    def should_exit(self) -> bool:
        return self._should_exit

    def _emit(self, message: Dict[str, Any]) -> None:
        if self._send_fn is not None:
            self._send_fn(message)

    def _publish_diagnostics(self, uri: str, text: str) -> None:
        diags = analyze_document(self.index, uri, text)
        self._emit(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {
                    "uri": uri,
                    "diagnostics": [d.to_dict() for d in diags],
                },
            }
        )

    def _refresh_linked_templates(self, py_path: Path) -> None:
        """Re-publish diagnostics for open templates whose owning view changed."""
        linked = self.index.templates_for_python_file(py_path)
        for tpl_path in linked:
            tpl_uri = path_to_file_uri(tpl_path)
            if tpl_uri in self._open_docs:
                self._publish_diagnostics(tpl_uri, self._open_docs[tpl_uri])
            else:
                text = self.index.get_document_text(tpl_path)
                if text is not None:
                    self._publish_diagnostics(tpl_uri, text)

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Process one incoming JSON-RPC 2.0 request or notification."""
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            root_uri = params.get("rootUri") or params.get("rootPath")
            if not root_uri:
                folders = params.get("workspaceFolders") or []
                if folders and isinstance(folders[0], dict):
                    root_uri = folders[0].get("uri")
            if isinstance(root_uri, str) and root_uri:
                root_path = file_uri_to_path(root_uri)
                if root_path is not None and root_path.is_dir():
                    self.index.scan_workspace(root_path)
            return self._ok(
                msg_id,
                {
                    "capabilities": {
                        "textDocumentSync": {
                            "openClose": True,
                            "change": 1,  # Full document sync
                            "save": {"includeText": True},
                        },
                        "definitionProvider": True,
                        "hoverProvider": True,
                        "codeActionProvider": {"codeActionKinds": ["quickfix"]},
                        "completionProvider": {
                            "resolveProvider": False,
                            "triggerCharacters": ['"', "'", "{", " ", "-", ":", "."],
                        },
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": _server_version(),
                    },
                },
            )

        if method == "initialized":
            return None

        if method == "shutdown":
            self._shutdown_requested = True
            return self._ok(msg_id, None)

        if method == "exit":
            self._should_exit = True
            return None

        if method == "textDocument/didOpen":
            td = params.get("textDocument") or {}
            uri = str(td.get("uri") or "")
            text = str(td.get("text") or "")
            if uri:
                self._open_docs[uri] = text
                updated = self.index.update_document(uri, text)
                self._publish_diagnostics(uri, text)
                if updated is not None and updated.suffix == ".py":
                    self._refresh_linked_templates(updated)
            return None

        if method == "textDocument/didChange":
            td = params.get("textDocument") or {}
            uri = str(td.get("uri") or "")
            changes = params.get("contentChanges") or []
            if uri and changes:
                text = str(changes[-1].get("text") or "")
                self._open_docs[uri] = text
                updated = self.index.update_document(uri, text)
                self._publish_diagnostics(uri, text)
                if updated is not None and updated.suffix == ".py":
                    self._refresh_linked_templates(updated)
            return None

        if method == "textDocument/didSave":
            td = params.get("textDocument") or {}
            uri = str(td.get("uri") or "")
            if uri:
                saved_text = params.get("text")
                if isinstance(saved_text, str):
                    self._open_docs[uri] = saved_text
                    updated = self.index.update_document(uri, saved_text)
                    self._publish_diagnostics(uri, saved_text)
                    if updated is not None and updated.suffix == ".py":
                        self._refresh_linked_templates(updated)
                elif uri in self._open_docs:
                    self._publish_diagnostics(uri, self._open_docs[uri])
            return None

        if method == "textDocument/didClose":
            td = params.get("textDocument") or {}
            uri = str(td.get("uri") or "")
            if uri:
                self._open_docs.pop(uri, None)
                self.index.close_document(uri)
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {"uri": uri, "diagnostics": []},
                    }
                )
            return None

        if method == "workspace/didChangeWatchedFiles":
            for change in params.get("changes") or []:
                c_uri = str(change.get("uri") or "")
                c_path = file_uri_to_path(c_uri)
                if c_path is not None and c_path.suffix == ".py":
                    if c_path.is_file():
                        disk_text = self.index.get_document_text(c_path)
                        if disk_text is not None:
                            self.index.update_document(c_uri, disk_text)
                            self._refresh_linked_templates(c_path)
                    else:
                        self.index.close_document(c_uri)
            return None

        if method == "textDocument/definition":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = str(td.get("uri") or "")
            doc_text = self._resolve_text(uri)
            if doc_text is None:
                return self._ok(msg_id, [])
            locs = goto_definition(
                self.index,
                uri,
                doc_text,
                int(pos.get("line", 0)),
                int(pos.get("character", 0)),
            )
            return self._ok(msg_id, [loc.to_dict() for loc in locs])

        if method == "textDocument/completion":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = str(td.get("uri") or "")
            doc_text = self._resolve_text(uri)
            if doc_text is None:
                return self._ok(msg_id, {"isIncomplete": False, "items": []})
            items = complete(
                self.index,
                uri,
                doc_text,
                int(pos.get("line", 0)),
                int(pos.get("character", 0)),
            )
            return self._ok(
                msg_id,
                {"isIncomplete": False, "items": [it.to_dict() for it in items]},
            )

        if method == "textDocument/hover":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = str(td.get("uri") or "")
            doc_text = self._resolve_text(uri)
            if doc_text is None:
                return self._ok(msg_id, None)
            result = hover(
                self.index,
                uri,
                doc_text,
                int(pos.get("line", 0)),
                int(pos.get("character", 0)),
            )
            return self._ok(msg_id, result.to_dict() if result is not None else None)

        if method == "textDocument/codeAction":
            td = params.get("textDocument") or {}
            ctx = params.get("context") or {}
            uri = str(td.get("uri") or "")
            diags = ctx.get("diagnostics") or []
            actions = code_actions(uri, diags if isinstance(diags, list) else [])
            return self._ok(msg_id, [a.to_dict() for a in actions])

        # Unknown request -> method not found; unknown notifications are silently ignored.
        if msg_id is not None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return None

    def _resolve_text(self, uri: str) -> Optional[str]:
        if uri in self._open_docs:
            return self._open_docs[uri]
        path = file_uri_to_path(uri)
        if path is None:
            return None
        return self.index.get_document_text(path)

    @staticmethod
    def _ok(msg_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def serve_streams(self, reader: BinaryIO, writer: BinaryIO) -> int:
        """Serve JSON-RPC messages over binary ``reader`` / ``writer`` until EOF or ``exit``."""
        self._send_fn = lambda payload: write_message(writer, payload)
        while not self._should_exit:
            try:
                msg = read_message(reader)
            except MalformedMessage as exc:
                log_failure(logger, exc, "djust-lsp skipped a message: %s", exc)
                write_message(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    },
                )
                continue
            if msg is None:
                break
            try:
                reply = self.handle_message(msg)
            except Exception as exc:
                log_failure(
                    logger,
                    exc,
                    "djust-lsp error handling %s",
                    msg.get("method"),
                    traceback=True,
                )
                if "id" in msg:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32603, "message": "Internal language server error"},
                    }
                else:
                    reply = None
            if reply is not None:
                write_message(writer, reply)
        return 0 if self._shutdown_requested else 1


def run_stdio(workspace_root: Optional[Path] = None) -> int:
    """Run ``djust lsp`` over standard input/output."""
    server = DjustLanguageServer(workspace_root)
    return server.serve_streams(sys.stdin.buffer, sys.stdout.buffer)


def run_tcp(
    host: str = "127.0.0.1", port: int = 2087, workspace_root: Optional[Path] = None
) -> int:
    """Run ``djust lsp`` over a local TCP socket (single-client loop for dev/remote)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(1)
        logger.info("djust-lsp listening on %s:%s", host, port)
        conn, _ = sock.accept()
        with conn:
            reader = conn.makefile("rb")
            writer = conn.makefile("wb")
            try:
                server = DjustLanguageServer(workspace_root)
                return server.serve_streams(reader, writer)
            finally:
                reader.close()
                writer.close()
