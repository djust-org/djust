# djust AI Reference Docs

Focused, standalone reference sections for AI code generation. Each file is self-contained and under 500 tokens.

Start with [Application engineering conventions](conventions.md). It explains
ownership, native-first decisions, verification and how application agents find
these references. The topic sections below are concise API examples.

## Sections

- [lifecycle.md](lifecycle.md) -- LiveView lifecycle: mount, refresh, render
- [events.md](events.md) -- Event handlers, decorators, parameter conventions
- [jit.md](jit.md) -- JIT serialization: handing QuerySets to the template
- [templates.md](templates.md) -- Template directives (dj-click, dj-model, etc.)
- [security.md](security.md) -- Authorization and input validation patterns
- [generic-views.md](generic-views.md) -- Ready-made list, detail, create, update and form pages; start here for CRUD
- [forms.md](forms.md) -- FormMixin and form handling
- [components.md](components.md) -- Components: the two component types and how views use them
- [loading-states.md](loading-states.md) -- Loading directives and background work
- [islands.md](islands.md) -- Islands: page regions that run their own queries and update alone

## Usage

Load individual sections into LLM context as needed, or use `../llms-full.txt` for a single-file reference.

## Component guides

- [Progressive Adoption (WSGI → SSE → WebSockets)](../website/guides/progressive-adoption.md) -- Day-1 Gunicorn WSGI mode (`minimal-wsgi`), curated `--template` starters, and `djust doctor --prod`.
- [Markdown editor](../website/guides/markdown-editor.md) -- Native form fields with optional Visual/Markdown editing, source preservation and shared theme variables.
