# djust for VS Code & Cursor

Official VS Code and Cursor extension powered by `djust lsp` — bringing inline LiveView diagnostics, Go-to-Definition, autocomplete, hover signatures, and quick fixes to Django + djust projects.

## Features

- **Inline Diagnostics** (live as you type, including unsaved edits across `.py` and `.html`):
  - `djust.T019` — Unknown or undecorated `@event_handler` referenced by `dj-click`, `dj-submit`, `dj-keydown`, etc. (with "Did you mean?" quick fixes).
  - `djust.T020` — Missing required handler parameters, unexpected `dj-value-*` keys, or duplicate positional + keyword bindings (ADR-036).
  - `djust.T021` — Mismatched `dj-value-*:<type>` wire hints or incompatible literal values (`dj-value-id:str` for an `int` param).
  - `djust.T022` — Reserved routing keys (`dj-value-view_id`, `dj-value-component_id`).
  - `djust.T030` — Unsupplied template variables and unexposed `mount()` attributes under `exposure_policy = "explicit"`.
  - `djust.T001` — Legacy `@click` / `@input` attributes with one-click quick fix to `dj-*`.
- **Go-to-Definition (`F12` / `Cmd+Click`)**:
  - Jump from `dj-click="handler"`, `dj-keydown="enter:handler"`, or `dj-value-param` straight to the Python `@event_handler` (and its exact parameter).
  - Jump from `{{ state_var }}` straight to `state(...)` or `get_context_data()` in Python (across view inheritance hierarchies).
  - Jump from `template_name = "app/view.html"` in Python straight to the HTML template.
- **Context-Aware Autocomplete**:
  - `{{ ` / `{% if ` → explicitly exposed `state()` fields, `get_context_data()` keys, and mixin providers (`record_lock`, `presence_count`, `offline_queue_config`, ...).
  - `dj-click="` → `@event_handler` names with typed signatures.
  - `dj-value-` → typed parameter attributes (`dj-value-item_id:int`) for the handler bound on the current HTML element.
  - `dj-` → all canonical djust event & UX directives.
- **Hover Documentation & Syntax Highlighting**:
  - Hover over `dj-*` directives, handler names, or `state()` fields for signatures and docstrings.
  - TextMate grammar injection highlights `dj-*`, `dj-value-*`, and `:int`/`:bool`/`:float`/`:json` type hints in HTML and Django HTML templates.

## Requirements

- `djust >= 2.1.0` installed in your project's Python environment (so `python -m djust lsp --stdio` is available).
- No extra Python packages required — `djust lsp` runs on the Python standard library.

## Configuration

| Setting | Default | Description |
|---|---|---|
| `djust.lsp.enabled` | `true` | Enable/disable the language server |
| `djust.lsp.pythonPath` | `""` | Python interpreter path (auto-detects `.venv` / `venv` / active Python extension interpreter when blank) |
| `djust.lsp.command` | `[]` | Custom command override (e.g. `["uv", "run", "djust", "lsp", "--stdio"]`) |
| `djust.lsp.trace.server` | `"off"` | LSP JSON-RPC trace level (`off`, `messages`, `verbose`) |

## Building & Installing Locally (VS Code or Cursor)

```bash
cd editors/vscode
npm install
npm run compile
npx @vscode/vsce package
code --install-extension djust-vscode-0.1.0.vsix    # VS Code
cursor --install-extension djust-vscode-0.1.0.vsix  # Cursor
```
