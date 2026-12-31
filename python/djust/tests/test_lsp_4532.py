"""Protocol, indexing, diagnostic, navigation & completion tests for ``djust lsp`` (#4532)."""

from __future__ import annotations

import io
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

from djust.lsp.analyzer import analyze_document, code_actions, complete, goto_definition, hover
from djust.lsp.indexer import WorkspaceIndex
from djust.lsp.protocol import (
    DiagnosticSeverity,
    file_uri_to_path,
    path_to_file_uri,
    read_message,
    write_message,
)
from djust.lsp.server import DjustLanguageServer, run_tcp


def _write_project(tmp_path: Path) -> Dict[str, Path]:
    """Create a realistic mini Django/djust project on disk for LSP testing."""
    app_dir = tmp_path / "tasks"
    tpl_dir = app_dir / "templates" / "tasks"
    tpl_dir.mkdir(parents=True)

    base_py = app_dir / "base.py"
    base_py.write_text(
        """from djust import LiveView, event_handler, state

class BaseBoardView(LiveView):
    exposure_policy = "explicit"
    board_title = state("Sprint Board")

    @event_handler
    def refresh_board(self) -> None:
        pass
""",
        encoding="utf-8",
    )

    views_py = app_dir / "views.py"
    views_py.write_text(
        '''from djust import LiveView, PresenceMixin, event_handler, state
from .base import BaseBoardView


class TaskBoardView(PresenceMixin, BaseBoardView):
    """Main interactive sprint task board."""

    template_name = "tasks/board.html"
    count = state(0)
    filter_text = state("")

    def mount(self, request, **kwargs):
        self.internal_secret = "never-exposed"

    def get_context_data(self, **kwargs):
        return {
            "tasks": [],
            "total_open": self.count,
        }

    @event_handler
    def add_task(self, title: str, priority: int = 1) -> None:
        """Create a new task with optional numeric priority."""
        self.count += 1

    @event_handler
    def delete_task(self, item_id: int, confirm: bool = False) -> None:
        """Delete a task by integer primary key."""
        self.count -= 1

    def helper_only(self) -> None:
        pass


class InlineCounterView(LiveView):
    exposure_policy = "explicit"
    value = state(0)
    template = """<div dj-root>
    <span>{{ value }}</span>
    <span>{{ missing_var }}</span>
    <button dj-click="typo_inc">+</button>
</div>"""

    @event_handler
    def increment(self, step: int = 1) -> None:
        self.value += step
''',
        encoding="utf-8",
    )

    board_html = tpl_dir / "board.html"
    board_html.write_text(
        """<div dj-root>
  <h1>{{ board_title }} ({{ count }})</h1>
  <p>Online: {{ presence_count }} / Open: {{ total_open }}</p>
  <button dj-click="add_task" dj-value-title="Ship LSP" dj-value-priority:int="2">Add</button>
  {% for task in tasks %}
    <button dj-click="delete_task" dj-value-item_id:int="{{ task.id }}">{{ task.title }}</button>
  {% endfor %}
</div>
""",
        encoding="utf-8",
    )

    return {
        "root": tmp_path,
        "base_py": base_py,
        "views_py": views_py,
        "board_html": board_html,
    }


# ---------------------------------------------------------------------------
# 1. JSON-RPC 2.0 Content-Length framing & URI helpers
# ---------------------------------------------------------------------------


def test_protocol_framing_roundtrip_and_utf8() -> None:
    buf = io.BytesIO()
    payload = {"jsonrpc": "2.0", "id": 1, "result": {"text": "djust — café 🚀"}}
    write_message(buf, payload)
    buf.seek(0)
    decoded = read_message(buf)
    assert decoded == payload
    assert read_message(buf) is None


def test_uri_path_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "my app" / "board.html"
    p.parent.mkdir(parents=True)
    p.write_text("<div/>", encoding="utf-8")
    uri = path_to_file_uri(p)
    assert uri.startswith("file://")
    resolved = file_uri_to_path(uri)
    assert resolved == p.resolve()


# ---------------------------------------------------------------------------
# 2. Pure-AST Workspace Indexing (inheritance, state(), mixins, template links)
# ---------------------------------------------------------------------------


def test_workspace_indexer_resolves_inheritance_state_context_and_mixins(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)

    views = index.views_for_template(files["board_html"])
    assert len(views) == 1
    view = views[0]
    assert view.name == "TaskBoardView"
    assert view.exposure_policy == "explicit"

    # Own + inherited @event_handler methods
    assert {"add_task", "delete_task", "refresh_board"} <= set(view.handlers)
    assert "helper_only" in view.undecorated_methods
    assert "helper_only" not in view.handlers

    # Typed parameter extraction
    add_params = {p.name: p for p in view.handlers["add_task"].params}
    assert add_params["title"].type_hint == "str"
    assert add_params["title"].required is True
    assert add_params["priority"].type_hint == "int"
    assert add_params["priority"].required is False

    # Exposed context: own state() + inherited state() + get_context_data() + PresenceMixin provider
    exposed = view.all_exposed_context()
    assert "count" in exposed
    assert "filter_text" in exposed
    assert "board_title" in exposed
    assert "tasks" in exposed
    assert "total_open" in exposed
    assert "presence_count" in exposed
    assert "internal_secret" not in exposed
    assert "internal_secret" in view.mount_attrs


# ---------------------------------------------------------------------------
# 3. Diagnostics: T019, T020, T021, T022, T030, T001 + inline templates + noqa
# ---------------------------------------------------------------------------


def test_clean_template_produces_zero_diagnostics(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)

    uri = path_to_file_uri(files["board_html"])
    diags = analyze_document(index, uri, files["board_html"].read_text(encoding="utf-8"))
    assert diags == []


def test_diagnostics_t019_t020_t021_t022_t030_t001(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)
    uri = path_to_file_uri(files["board_html"])

    broken_html = """<div dj-root>
  <button dj-click="add_tsak">Typo</button>
  <button dj-click="helper_only">Undecorated</button>
  <button dj-click="delete_task">Missing required item_id</button>
  <button dj-click="delete_task" dj-value-item_id:int="1" dj-value-bogus="x">Extra arg</button>
  <button dj-click="delete_task" dj-value-item_id:str="1">Wrong wire hint</button>
  <button dj-click="delete_task" dj-value-item_id="not-an-int">Bad literal</button>
  <button dj-click="add_task" dj-value-title="ok" dj-value-view_id="123">Routing key</button>
  <button @click="refresh_board">Legacy syntax</button>
  <p>{{ internal_secret }}</p>
  <p>{{ totally_unknown_var }}</p>
</div>
"""
    diags = analyze_document(index, uri, broken_html)
    by_code: Dict[str, List[Any]] = {}
    for d in diags:
        by_code.setdefault(str(d.code), []).append(d)

    # T019: typo with did-you-mean suggestion + undecorated method
    t019 = by_code.get("djust.T019", [])
    assert len(t019) == 2
    typo_diag = next(d for d in t019 if "add_tsak" in d.message)
    assert "add_task" in typo_diag.message
    assert typo_diag.data and typo_diag.data["replacement"] == "add_task"
    undec_diag = next(d for d in t019 if "helper_only" in d.message)
    assert "@event_handler" in undec_diag.message

    # T020: missing required arg + unexpected dj-value-bogus
    t020 = by_code.get("djust.T020", [])
    assert any("missing required" in d.message.lower() and "item_id" in d.message for d in t020)
    assert any("bogus" in d.message for d in t020)

    # T021: wrong wire hint (:str vs int) + bad literal ("not-an-int" vs int)
    t021 = by_code.get("djust.T021", [])
    assert any(":str" in d.message for d in t021)
    assert any("not-an-int" in d.message for d in t021)

    # T022: reserved routing key view_id
    t022 = by_code.get("djust.T022", [])
    assert len(t022) == 1
    assert "view_id" in t022[0].message

    # T001: legacy @click warning with quick-fix metadata
    t001 = by_code.get("djust.T001", [])
    assert len(t001) == 1
    assert t001[0].severity == DiagnosticSeverity.WARNING
    assert t001[0].data == {"fix_kind": "replace", "replacement": "dj-click"}

    # T030: unexposed mount attr (with state() hint) + totally unknown var
    t030 = by_code.get("djust.T030", [])
    assert any(
        "internal_secret" in d.message and "internal_secret = state(" in d.message for d in t030
    )
    assert any("totally_unknown_var" in d.message for d in t030)


def test_inline_call_args_and_shortcut_goto_definition(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)
    uri = path_to_file_uri(files["board_html"])

    html = (
        "<div dj-root>"
        "<button dj-click=\"delete_task('bad-int')\">Bad inline arg</button>"
        '<button dj-click="delete_task(1)" dj-value-item_id:int="1">Dup</button>'
        '<input dj-keydown.enter="refresh_board" />'
        '<div dj-shortcut="ctrl+r:refresh_board">Shortcut</div>'
        "</div>"
    )
    diags = analyze_document(index, uri, html)
    codes = {d.code for d in diags}
    assert "djust.T021" in codes
    assert "djust.T020" in codes

    # Go-to-Definition on dot-modified directive dj-keydown.enter="refresh_board" -> base.py
    col_mod = html.index("refresh_board") + 3
    locs_mod = goto_definition(index, uri, html, 0, col_mod)
    assert len(locs_mod) == 1
    assert file_uri_to_path(locs_mod[0].uri) == files["base_py"].resolve()

    # Go-to-Definition on shortcut syntax ctrl+r:refresh_board -> base.py
    col_sc = html.rindex("refresh_board") + 3
    locs_sc = goto_definition(index, uri, html, 0, col_sc)
    assert len(locs_sc) == 1
    assert file_uri_to_path(locs_sc[0].uri) == files["base_py"].resolve()


def test_diagnostics_respect_noqa_comments_and_loop_locals(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)
    uri = path_to_file_uri(files["board_html"])

    html = """<div dj-root>
  {% with label="Hi" %}
    <span>{{ label }}</span>
  {% endwith %}
  <button dj-click="dynamic_event">Ok</button> {# noqa: T019 -- registered dynamically #}
  <span>{{ dynamic_ctx }}</span> {# noqa: T030 -- injected by middleware #}
</div>
"""
    diags = analyze_document(index, uri, html)
    assert diags == []


def test_inline_template_diagnostics_report_python_line_numbers(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)

    py_uri = path_to_file_uri(files["views_py"])
    py_text = files["views_py"].read_text(encoding="utf-8")
    diags = analyze_document(index, py_uri, py_text)

    codes = {d.code for d in diags}
    assert "djust.T019" in codes
    assert "djust.T030" in codes

    t019 = next(d for d in diags if d.code == "djust.T019")
    py_lines = py_text.splitlines()
    assert "typo_inc" in py_lines[t019.range.start.line]

    t030 = next(d for d in diags if d.code == "djust.T030")
    assert "missing_var" in py_lines[t030.range.start.line]


# ---------------------------------------------------------------------------
# 4. Go-to-Definition (dj-click, dj-value-*, {{ state }}, template_name)
# ---------------------------------------------------------------------------


def test_goto_definition_across_handlers_params_state_and_template_name(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)

    html_uri = path_to_file_uri(files["board_html"])
    html_text = files["board_html"].read_text(encoding="utf-8")
    html_lines = html_text.splitlines()

    # 1. dj-click="add_task" -> def add_task in views.py
    line_add = next(i for i, ln in enumerate(html_lines) if 'dj-click="add_task"' in ln)
    col_add = html_lines[line_add].index("add_task") + 2
    locs = goto_definition(index, html_uri, html_text, line_add, col_add)
    assert len(locs) == 1
    assert file_uri_to_path(locs[0].uri) == files["views_py"].resolve()
    views_lines = files["views_py"].read_text(encoding="utf-8").splitlines()
    assert "def add_task" in views_lines[locs[0].range.start.line]

    # 2. dj-value-item_id:int -> item_id parameter of delete_task in views.py
    line_del = next(i for i, ln in enumerate(html_lines) if "dj-value-item_id" in ln)
    col_param = html_lines[line_del].index("dj-value-item_id") + len("dj-value-") + 2
    param_locs = goto_definition(index, html_uri, html_text, line_del, col_param)
    assert len(param_locs) == 1
    assert file_uri_to_path(param_locs[0].uri) == files["views_py"].resolve()
    assert "def delete_task" in views_lines[param_locs[0].range.start.line]

    # 3. {{ board_title }} -> inherited state() field in base.py
    line_title = next(i for i, ln in enumerate(html_lines) if "{{ board_title }}" in ln)
    col_title = html_lines[line_title].index("board_title") + 2
    state_locs = goto_definition(index, html_uri, html_text, line_title, col_title)
    assert len(state_locs) == 1
    assert file_uri_to_path(state_locs[0].uri) == files["base_py"].resolve()
    base_lines = files["base_py"].read_text(encoding="utf-8").splitlines()
    assert "board_title = state" in base_lines[state_locs[0].range.start.line]

    # 4. template_name = "tasks/board.html" in views.py -> board.html
    py_uri = path_to_file_uri(files["views_py"])
    py_text = files["views_py"].read_text(encoding="utf-8")
    line_tpl = next(
        i for i, ln in enumerate(views_lines) if 'template_name = "tasks/board.html"' in ln
    )
    col_tpl = views_lines[line_tpl].index("tasks/board.html") + 3
    tpl_locs = goto_definition(index, py_uri, py_text, line_tpl, col_tpl)
    assert len(tpl_locs) == 1
    assert file_uri_to_path(tpl_locs[0].uri) == files["board_html"].resolve()


# ---------------------------------------------------------------------------
# 5. Autocomplete, Hover & Quick-Fix Code Actions
# ---------------------------------------------------------------------------


def test_autocomplete_for_state_handlers_directives_and_typed_params(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)
    uri = path_to_file_uri(files["board_html"])

    # 1. Inside {{ ... }} -> exposed state(), get_context_data(), mixin providers
    tpl_expr = "<div dj-root>{{ "
    items = complete(index, uri, tpl_expr, 0, len(tpl_expr))
    labels = {it.label for it in items}
    assert {
        "count",
        "filter_text",
        "board_title",
        "tasks",
        "total_open",
        "presence_count",
    } <= labels
    assert "internal_secret" not in labels

    # 2. Inside dj-click="..." -> @event_handler names (own + inherited, not undecorated)
    tpl_event = '<button dj-click="'
    ev_items = complete(index, uri, tpl_event, 0, len(tpl_event))
    ev_labels = {it.label for it in ev_items}
    assert {"add_task", "delete_task", "refresh_board"} <= ev_labels
    assert "helper_only" not in ev_labels

    # 3. Typing dj-value- on a tag bound to delete_task -> typed dj-value-* params!
    tpl_param = '<button dj-click="delete_task" dj-value-'
    param_items = complete(index, uri, tpl_param, 0, len(tpl_param))
    param_labels = {it.label for it in param_items}
    assert "dj-value-item_id:int" in param_labels
    assert "dj-value-confirm:bool" in param_labels

    # 4. Inside HTML tag typing dj- -> all djust directives
    tpl_dir = "<button dj-"
    dir_items = complete(index, uri, tpl_dir, 0, len(tpl_dir))
    dir_labels = {it.label for it in dir_items}
    assert {"dj-click", "dj-submit", "dj-offline-queue", "dj-loading.disable"} <= dir_labels


def test_hover_and_code_actions(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    index = WorkspaceIndex(tmp_path)
    index.scan_workspace(tmp_path)
    uri = path_to_file_uri(files["board_html"])
    html_text = files["board_html"].read_text(encoding="utf-8")
    lines = html_text.splitlines()

    # Hover on handler name shows signature & docstring
    line_add = next(i for i, ln in enumerate(lines) if 'dj-click="add_task"' in ln)
    col_add = lines[line_add].index("add_task") + 2
    h = hover(index, uri, html_text, line_add, col_add)
    assert h is not None
    assert "add_task" in h.contents
    assert "priority: int" in h.contents
    assert "Create a new task" in h.contents

    # Quick-fix code actions for T001 (@click) and T019 (typo)
    diags = analyze_document(
        index,
        uri,
        '<button @click="add_tsak">Fix me</button>',
    )
    raw_diags = [d.to_dict() for d in diags]
    actions = code_actions(uri, raw_diags)
    titles = [a.title for a in actions]
    assert any("dj-click" in t for t in titles)


# ---------------------------------------------------------------------------
# 6. Full End-to-End Subprocess LSP JSON-RPC 2.0 Integration Test (`djust lsp`)
# ---------------------------------------------------------------------------


def test_lsp_server_live_cross_file_refresh_in_process(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    emitted: List[Dict[str, Any]] = []
    server = DjustLanguageServer(send_fn=emitted.append)

    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"rootUri": path_to_file_uri(tmp_path)},
        }
    )
    assert init_resp is not None
    assert init_resp["result"]["capabilities"]["definitionProvider"] is True
    assert init_resp["result"]["capabilities"]["hoverProvider"] is True
    assert init_resp["result"]["capabilities"]["codeActionProvider"] == {
        "codeActionKinds": ["quickfix"]
    }

    board_uri = path_to_file_uri(files["board_html"])
    views_uri = path_to_file_uri(files["views_py"])

    # Open template calling a handler not yet added to TaskBoardView -> T019
    emitted.clear()
    server.handle_message(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": board_uri,
                    "languageId": "html",
                    "version": 1,
                    "text": '<div dj-root><button dj-click="archive_all">Archive</button></div>',
                }
            },
        }
    )
    assert emitted
    first_diags = emitted[-1]["params"]["diagnostics"]
    assert any(d["code"] == "djust.T019" for d in first_diags)

    # Now add `@event_handler def archive_all(self)` in views.py via didChange (unsaved!)
    emitted.clear()
    updated_py = (
        files["views_py"]
        .read_text(encoding="utf-8")
        .replace(
            "    def helper_only(self) -> None:",
            "    @event_handler\n    def archive_all(self) -> None:\n        pass\n\n    def helper_only(self) -> None:",
        )
    )
    server.handle_message(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {
                "textDocument": {"uri": views_uri, "version": 2},
                "contentChanges": [{"text": updated_py}],
            },
        }
    )
    # Linked board.html must be re-analyzed automatically with 0 diagnostics!
    board_publishes = [
        m
        for m in emitted
        if m.get("method") == "textDocument/publishDiagnostics" and m["params"]["uri"] == board_uri
    ]
    assert board_publishes
    assert board_publishes[-1]["params"]["diagnostics"] == []


def test_lsp_subprocess_stdio_end_to_end(tmp_path: Path) -> None:
    """Spawn ``python -m djust lsp --stdio`` and run a real LSP 3.17 session."""
    files = _write_project(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "djust", "lsp", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    try:
        # 1. initialize
        write_message(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"rootUri": path_to_file_uri(tmp_path), "capabilities": {}},
            },
        )
        init_msg = read_message(proc.stdout)
        assert init_msg is not None
        assert init_msg["id"] == 1
        assert init_msg["result"]["serverInfo"]["name"] == "djust-lsp"

        # 2. initialized + didOpen on board.html with a deliberate type mismatch
        write_message(proc.stdin, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
        board_uri = path_to_file_uri(files["board_html"])
        write_message(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": board_uri,
                        "languageId": "html",
                        "version": 1,
                        "text": '<div dj-root><button dj-click="delete_task" dj-value-item_id:str="abc">X</button></div>',
                    }
                },
            },
        )
        diag_notif = read_message(proc.stdout)
        assert diag_notif is not None
        assert diag_notif["method"] == "textDocument/publishDiagnostics"
        codes = {d["code"] for d in diag_notif["params"]["diagnostics"]}
        assert "djust.T021" in codes

        # 3. textDocument/definition on delete_task
        write_message(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "textDocument/definition",
                "params": {
                    "textDocument": {"uri": board_uri},
                    "position": {"line": 0, "character": 36},
                },
            },
        )
        def_resp = read_message(proc.stdout)
        assert def_resp is not None
        assert def_resp["id"] == 2
        assert len(def_resp["result"]) == 1
        assert file_uri_to_path(def_resp["result"][0]["uri"]) == files["views_py"].resolve()

        # 4. textDocument/completion inside dj-click
        write_message(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "textDocument/completion",
                "params": {
                    "textDocument": {"uri": board_uri},
                    "position": {"line": 0, "character": 32},
                },
            },
        )
        comp_resp = read_message(proc.stdout)
        assert comp_resp is not None
        assert comp_resp["id"] == 3
        comp_labels = {it["label"] for it in comp_resp["result"]["items"]}
        assert "delete_task" in comp_labels

        # 5. shutdown + exit
        write_message(proc.stdin, {"jsonrpc": "2.0", "id": 4, "method": "shutdown", "params": None})
        shut_resp = read_message(proc.stdout)
        assert shut_resp is not None and shut_resp["id"] == 4
        write_message(proc.stdin, {"jsonrpc": "2.0", "method": "exit", "params": None})
        rc = proc.wait(timeout=5)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)


def test_lsp_tcp_transport_accepts_client(tmp_path: Path) -> None:
    files = _write_project(tmp_path)
    # Pick a free ephemeral localhost port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    thread = threading.Thread(
        target=run_tcp,
        kwargs={"host": "127.0.0.1", "port": port, "workspace_root": tmp_path},
        daemon=True,
    )
    thread.start()

    # Wait briefly for listener to bind
    conn: socket.socket | None = None
    for _ in range(30):
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            break
        except OSError:
            time.sleep(0.05)
    assert conn is not None

    try:
        rfile = conn.makefile("rb")
        wfile = conn.makefile("wb")
        write_message(
            wfile,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"rootUri": path_to_file_uri(files["root"])},
            },
        )
        resp = read_message(rfile)
        assert resp is not None and resp["id"] == 1
        assert resp["result"]["serverInfo"]["name"] == "djust-lsp"
        write_message(wfile, {"jsonrpc": "2.0", "id": 2, "method": "shutdown"})
        read_message(rfile)
        write_message(wfile, {"jsonrpc": "2.0", "method": "exit"})
        rfile.close()
        wfile.close()
    finally:
        conn.close()
    thread.join(timeout=3)


def test_vscode_extension_manifest_grammar_and_snippets() -> None:
    """Validate the packaged VS Code / Cursor extension assets under editors/vscode/."""
    import json

    repo_root = Path(__file__).resolve().parents[3]
    ext_dir = repo_root / "editors" / "vscode"
    pkg = json.loads((ext_dir / "package.json").read_text(encoding="utf-8"))
    assert pkg["name"] == "djust-vscode"
    assert pkg["main"] == "./out/extension.js"
    assert "djust.lsp.enabled" in pkg["contributes"]["configuration"]["properties"]
    assert "djust.lsp.pythonPath" in pkg["contributes"]["configuration"]["properties"]
    assert "djust.lsp.command" in pkg["contributes"]["configuration"]["properties"]
    cmd_ids = {c["command"] for c in pkg["contributes"]["commands"]}
    assert {"djust.restartServer", "djust.showOutput"} <= cmd_ids

    grammar = json.loads(
        (ext_dir / "syntaxes" / "djust-html.tmLanguage.json").read_text(encoding="utf-8")
    )
    assert grammar["scopeName"] == "djust.html.injection"
    assert "djust-value-attr" in grammar["repository"]
    assert "djust-directive-attr" in grammar["repository"]

    snippets = json.loads((ext_dir / "snippets" / "djust.json").read_text(encoding="utf-8"))
    assert "djust LiveView Class" in snippets
    assert "djust @event_handler" in snippets

    ext_ts = (ext_dir / "src" / "extension.ts").read_text(encoding="utf-8")
    assert '"lsp", "--stdio"' in ext_ts
