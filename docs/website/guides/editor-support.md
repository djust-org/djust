---
title: "Editor Support (LSP, VS Code & Cursor)"
slug: editor-support
section: guides
order: 42
level: intermediate
description: "Set up djust lsp and the official VS Code / Cursor extension for inline template diagnostics, Go-to-Definition, autocomplete, and hover docs."
---

# Editor Support (`djust lsp`, VS Code & Cursor)

`djust lsp` ships a zero-dependency **Language Server Protocol (LSP 3.17)** server inside djust itself, paired with the official VS Code / Cursor extension in [`editors/vscode/`](https://github.com/djust-org/djust/tree/main/editors/vscode).

It wraps djust's canonical static directive registries (`djust._template_bindings`) and explicit-exposure variable checks (`djust_typecheck`) using pure-AST Python indexing — **your view modules are never imported or executed** while editing.

## What You Get in Your Editor

### 1. Live Inline Diagnostics

Edits to `.html` templates and `.py` `LiveView` files (including unsaved buffers and inline `template = """..."""` strings) publish diagnostics immediately:

| Code | Severity | What it catches |
|---|---|---|
| `djust.T019` | Error | Unknown or undecorated `@event_handler` referenced in `dj-click`, `dj-submit`, `dj-keydown`, etc. (with "Did you mean?" quick fix) |
| `djust.T020` | Error | Missing required handler parameters, unexpected `dj-value-*` keys, or duplicate positional + keyword arguments (ADR-036) |
| `djust.T021` | Error | Incompatible `dj-value-*:<type>` wire hints (e.g. `dj-value-item_id:str` for `item_id: int`) or non-coercible literal values |
| `djust.T022` | Error | Reserved routing keys supplied via `dj-value-view_id` or `dj-value-component_id` |
| `djust.T030` | Error / Warning | Unsupplied template variables or unexposed `mount()` attributes under `exposure_policy = "explicit"` |
| `djust.T001` | Warning | Legacy `@click` / `@input` attributes with a one-click quick fix to `dj-*` |

Inline suppressions follow the same comment syntax as `djust_typecheck`:

```html
<button dj-click="dynamic_event">Run</button> {# noqa: T019 -- registered dynamically #}
```

### 2. Cross-File Go-to-Definition (`F12` / `Cmd+Click`)

- `dj-click="delete_task"` or `dj-keydown="enter:submit"` → jumps to `@event_handler def delete_task(...)` (following `LiveView` inheritance).
- `dj-value-item_id:int` → jumps straight to the `item_id` parameter inside the bound handler signature.
- `{{ board_title }}` → jumps to `board_title = state(...)` or `get_context_data()` in Python.
- `template_name = "tasks/board.html"` in Python → opens the target HTML template.

### 3. Context-Aware Autocomplete & Hover

- Inside `{{ ` or `{% if `: suggests explicitly exposed `state()` fields, `get_context_data()` keys, and mixin providers (`record_lock`, `presence_count`, `offline_queue_config`, ...).
- Inside `dj-click="`: suggests `@event_handler` names with typed signatures and docstrings.
- Typing `dj-value-` on an element carrying a `dj-*` event attribute: suggests typed `dj-value-<param>:<type>` attributes matching the bound handler's signature.
- Typing `dj-` inside an HTML tag: suggests all canonical djust directives (`dj-click`, `dj-loading.disable`, `dj-offline-queue`, `dj-virtual`, ...).

## Running `djust lsp`

Start the server directly over stdio (default) or TCP:

```bash
djust lsp --stdio
# or
python -m djust lsp --stdio
# or over TCP for remote / debugging workflows
djust lsp --tcp 127.0.0.1:2087 --workspace /path/to/project
```

No extra Python dependencies are required.

## VS Code & Cursor Extension

The extension lives in `editors/vscode/` and automatically discovers your project's `.venv` / `venv` (or uses `djust.lsp.pythonPath` / `djust.lsp.command`).

Build and install locally:

```bash
cd editors/vscode
npm install
npm run compile
npm run package
code --install-extension djust-vscode-0.1.0.vsix    # VS Code
cursor --install-extension djust-vscode-0.1.0.vsix  # Cursor
```

### Extension Settings

| Setting | Default | Description |
|---|---|---|
| `djust.lsp.enabled` | `true` | Enable or disable `djust lsp` |
| `djust.lsp.pythonPath` | `""` | Python interpreter with `djust` installed (auto-detected if empty) |
| `djust.lsp.command` | `[]` | Custom command override (e.g. `["uv", "run", "djust", "lsp", "--stdio"]`) |
| `djust.lsp.trace.server` | `"off"` | Trace JSON-RPC traffic (`off`, `messages`, `verbose`) |

## Neovim, Helix & Zed

Any LSP 3.17 editor can talk to `djust lsp --stdio` directly.

### Neovim (`nvim-lspconfig` / `vim.lsp.config`)

```lua
vim.lsp.config("djust", {
  cmd = { "djust", "lsp", "--stdio" },
  filetypes = { "html", "htmldjango", "python" },
  root_markers = { "manage.py", "pyproject.toml", ".git" },
})
vim.lsp.enable("djust")
```

### Helix (`~/.config/helix/languages.toml`)

```toml
[language-server.djust-lsp]
command = "djust"
args = ["lsp", "--stdio"]

[[language]]
name = "html"
language-servers = ["djust-lsp"]
```

### Zed (`settings.json`)

Point a custom language server entry at `djust lsp --stdio` for HTML, Django HTML, and Python buffers.
