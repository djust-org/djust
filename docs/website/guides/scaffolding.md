---
title: "Scaffolding Generator"
slug: scaffolding
section: guides
order: 15
level: beginner
description: "Generate a complete CRUD LiveView from a model name and field definitions using djust_gen_live."
---

# Scaffolding Generator

Generate a complete CRUD LiveView from a model name and field definitions.

For a new Django project, start with [Installation](../getting-started/installation.md#create-a-new-project). The commands below run inside an existing project with djust installed.

## Quick Start

```bash
python manage.py djust_gen_live blog Post title:string body:text published:boolean
```

This creates:

| File | Description |
|------|-------------|
| `blog/views.py` | `PostListView` with mount, search, show, create, update, delete handlers |
| `blog/urls.py` | URL routing using `live_session()` |
| `blog/templates/blog/post_list.html` | List + detail panel with `dj-*` directives |
| `blog/tests.py` | Basic test scaffold |

The generated template starts with `{% extends "blog/base.html" %}`, and no base template is generated. Create one (see [After Generation](#after-generation)) or edit the `{% extends %}` line.

## Usage

```
python manage.py djust_gen_live <app_name> <ModelName> [field:type ...] [options]
```

### Arguments

| Argument | Description |
|----------|-------------|
| `app_name` | Django app name (directory must exist) |
| `model_name` | PascalCase model name (e.g. `Post`, `BlogPost`) |
| `fields` | Field definitions as `name:type` pairs |

### Options

| Option | Description |
|--------|-------------|
| `--dry-run` | Preview files without writing |
| `--force` | Overwrite existing files |
| `--no-tests` | Skip generating test file |
| `--api` | Generate JSON API (`render_json`) instead of HTML |

## Supported Field Types

| Type | Django Model Field | Form Input |
|------|-------------------|------------|
| `string` | `CharField` | `<input type="text">` |
| `text` | `TextField` | `<textarea>` |
| `integer` | `IntegerField` | `<input type="number">` |
| `float` | `FloatField` | `<input type="number" step="any">` |
| `decimal` | `DecimalField` | `<input type="number" step="0.01">` |
| `boolean` | `BooleanField` | `<input type="checkbox">` |
| `date` | `DateField` | `<input type="date">` |
| `datetime` | `DateTimeField` | `<input type="datetime-local">` |
| `email` | `EmailField` | `<input type="email">` |
| `url` | `URLField` | `<input type="url">` |
| `slug` | `SlugField` | `<input type="text">` |
| `fk:Model` | `ForeignKey` | `<input type="number">` (ID) |

## Examples

### Basic CRUD

```bash
python manage.py djust_gen_live blog Post title:string body:text
```

### With Foreign Key

```bash
python manage.py djust_gen_live blog Post title:string body:text author:fk:User
```

### Preview Without Writing

```bash
python manage.py djust_gen_live blog Post title:string --dry-run
```

### JSON API Mode

```bash
python manage.py djust_gen_live blog Post title:string body:text --api
```

### Overwrite Existing

```bash
python manage.py djust_gen_live blog Post title:string --force
```

## Generated Code Patterns

### Views

The generated view uses standard djust patterns:

- `mount()` initializes state
- `_compute()` re-queries the database
- `@event_handler()` decorates all event handlers
- Search uses `Q` objects for OR logic across text fields
- CRUD operations: `create`, `show`, `update`, `delete`

### URLs

Routes use `live_session()` for proper WebSocket support:

```python
from djust.routing import live_session

urlpatterns = [
    *live_session("/blog", [
        path("post/", PostListView.as_view(), name="post_list"),
    ]),
]
```

### Templates

Generated templates use djust directives:

- `dj-root` / `dj-view` for LiveView binding
- `dj-input` for real-time search
- `dj-click` / `dj-submit` for event handlers
- `dj-value-*` for passing parameters
- `dj-confirm` for delete confirmation
- `dj-loading` for loading states

## After Generation

1. Add your app to `INSTALLED_APPS`
2. Add `'yourapp.views'` to `LIVEVIEW_ALLOWED_MODULES`
3. Include `yourapp.urls` in your root URL conf
4. Create the model in `yourapp/models.py`
5. Run `python manage.py makemigrations && python manage.py migrate`
6. Create `yourapp/templates/yourapp/base.html` with `{% block title %}` and
   `{% block content %}` (or change the generated template's `{% extends %}`
   line). Without it, rendering fails with `TemplateDoesNotExist`. A minimal one:

   ```html
   <!DOCTYPE html>
   <html>
   <head><title>{% block title %}{% endblock %}</title></head>
   <body>{% block content %}{% endblock %}</body>
   </html>
   ```

## Project and app scaffolding

Beyond per-model CRUD generation, the `djust` CLI ships four commands for
bootstrapping whole projects and apps:

```bash
# Use the latest published CLI, even if an older tool is installed
uvx djust@latest new myapp

# Curated 2.0 starter kits (minimal-wsgi, saas, ai-chat, crud-generic)
uvx djust@latest new myapp --template minimal-wsgi
uvx djust@latest new myapp --template saas
uvx djust@latest new myapp --template ai-chat
uvx djust@latest new myapp --template crud-generic

# Pre-canned feature combos
uvx djust@latest new myapp --with-auth --with-db --with-presence --with-streaming

# Generate models, admin, migrations and views from a JSON schema
uvx djust@latest new myapp --from-schema schema.json

# A placeholder page instead of the themed demo
uvx djust@latest new myapp --bare

# Add djust to an existing Django project (run beside manage.py)
uvx djust@latest init

# Add an app to an existing project, mirroring Django's own name
python -m djust startapp myapp
```

### `djust new`

`djust new <name>` creates a full Django project layout pre-configured for
djust:

| What you get | Default | Toggled by |
|---|---|---|
| Django project + initial app | always | — |
| Template backend and `LIVEVIEW_ALLOWED_MODULES` | always | — |
| WebSocket routing wired into `asgi.py` | always | — |
| Auth + login/logout LiveViews | off | `--with-auth` |
| Django models, admin, and database-backed views | off | `--with-db` |
| `PresenceMixin` example | off | `--with-presence` |
| Stream-friendly base templates | off | `--with-streaming` |
| Models generated from a JSON schema | off | `--from-schema schema.json` |
| Demo page: live list, theme switcher, docs links | on | Replace with a placeholder via `--bare` |
| Component library (`djust.components`), with its stylesheet left unlinked | on | `--bare` omits it |
| Create `.venv`, install dependencies, migrate, and check | on | Skip with `--no-setup` |

The themed scaffold enables `djust.theming` and `djust.components`, and its
`requirements.txt` requests `djust[components]`. Its base template is plain
markup (`<header>`, `<main>`, `<footer>`) on the theme pack's tokens and
component classes (`.card`, `.btn`, `.input`, ...). The settings state

```python
DJUST_CONFIG = {
    "theme": {"component_catalog_css": False},
}
```

so `{% theme_head %}` does not link the component catalog's stylesheet
(`djust_components/components.css`, about 330 KB) on every page. Set it to
`True` once a page renders catalog tags such as `{% modal %}`, `{% data_table %}`
or `{% app_shell %}`. Until 2.0 the scaffold used `{% app_shell %}` and every
page loaded that stylesheet (#4003). This also applies to non-bare projects
generated with `--with-db` or `--from-schema`.

`--bare` keeps the core `djust` requirement, omits both bundled apps, and
writes this explicit opt-out from the theming hint:

```python
DJUST_CONFIG = {"suppress_checks": ["I002"]}
```

If `djust.components` is enabled without its optional `markdown` or `nh3`
dependency, loading the component library raises `ImproperlyConfigured`
naming the missing dependency and asking for `pip install "djust[components]"`.
These scaffold changes affect new projects only; existing projects are unaffected.

`--from-schema` reads a small JSON file describing models and fields, then
generates models, admin, migrations, LiveViews and templates in one step.
Handy for spikes.

Setup installs only into the new project's `.venv`, even when another
environment is active, and stops at the first failed step. Afterwards, start
the server with:

```bash
cd myapp
make dev
```

The generated `Makefile` runs the project's `.venv` interpreter, so no
activation is needed. With `--no-setup`, `djust new` prints the setup commands
to run before `make dev`.

### `djust init`

`djust init` adds djust to the Django project in the current directory: a
marked settings block (apps, `ASGI_APPLICATION`, and a channel layer; it does
not edit `TEMPLATES` unless you pass `--templates`), a djust `asgi.py` (only when the existing one is
Django's default for the same settings module), the `djust`, `channels`, and
`uvicorn[standard]` packages, and a final `manage.py check`. It does not edit
`urls.py`: when the URLconf does not route djust's SSE transport
(`djust.sse.sse_urlpatterns`), `init` prints the lines to add. A package the
project already declares keeps its specifier: on a uv project `init` runs
`uv add` only for the ones missing from `[project].dependencies`, and on a
`requirements.txt` project it appends only the missing lines. A declared
package keeps its version specifier, including one looser than the running
djust (`djust>=1.0` is left as it is). If the declared `uvicorn` lacks the
`[standard]` extra, which carries the WebSocket library, `init` adds the extra
and keeps the specifier: `uv add 'uvicorn[standard]'` on a uv project, and an
in-place edit of that line in `requirements.txt`. A requirement in an included
file (`-r base.txt`) is never edited.

| Option | Effect |
|---|---|
| `--dry-run` | Print the diff and the install command without changing anything |
| `--no-install` | Edit files only; skip installing packages and the check |
| `--force` | Edit files even if they have uncommitted changes in git |
| `--templates` | Also append a block that puts `DjustTemplateBackend` first in `TEMPLATES` (default: only report it). Read the [known differences](../getting-started/installation.md#rendering-your-other-templates-with-djust) first |
| `--settings MODULE` | Settings module to edit when `manage.py` does not name it |

Exit status is `0` on success, `1` when `init` refused before writing, and
`2` when files were written but a step needs attention (a customized
`asgi.py`, a `TEMPLATES` that `--templates` could not edit, a failed install, or a failed check). The
[installation guide](../getting-started/installation.md#add-djust-to-an-existing-project)
describes each change.

### `startapp`

`python -m djust startproject` was removed in 2.0: use `djust new` for a
complete project. `python -m djust startapp myapp`
generates an app with a starter view and template inside an existing project;
you still need to register the app and include its URLs.

## AI agent discovery

Generated projects include an `AGENTS.md` pointing at the canonical
[application conventions](../../ai/conventions.md) and the focused API
references, plus `djust_ai suggest` and `djust_ai inventory` for discovery,
and `manage.py check` and `djust_audit --ast` before finishing.
Add project-specific rules there. Note that `djust new` does not
rewrite an existing project directory; for an existing application, add the
pointer to whatever agent entry file it already has. Agents do not
automatically read a dependency's docs.

### `djust_ai_context`

`python manage.py djust_ai_context` generates a context file for an AI coding
assistant from the installed djust version and your project: the template
directives, lifecycle methods, decorators and conventions, a short security
section, and (when the project defines them) your views, handlers, components and
URL routes. It is generated output: rerun it after upgrading djust or adding
views, and keep your own rules in a separate file.

| Option | Effect |
|---|---|
| `--format claude` (default) | Write `CLAUDE.md` |
| `--format cursor` | Write `.cursorrules` |
| `--format copilot` | Write `.github/copilot-instructions.md` |
| `--output PATH` | Write to `PATH` instead of the format's default location |
| `--print` | Print the text to stdout and write nothing |
| `--force` | Replace the target file if it already exists |

The default paths are relative to the directory you run the command from. If
the target file already exists the command refuses, prints the path, and exits
with status 1 without touching it: the generated file replaces the whole file,
so a hand-written `CLAUDE.md` would otherwise be lost. Pass `--force` to
overwrite it, `--output` to write somewhere else, or `--print` to look at the
generated text first.
