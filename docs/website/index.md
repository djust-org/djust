# djust Documentation

djust is a hybrid Python/Rust framework that brings Phoenix LiveView-style reactive server-side rendering to Django. Build real-time UIs with Python — no JavaScript framework required.

---

## Getting Started

New to djust? Start here.

|                                                              |                                                                 |
| ------------------------------------------------------------ | --------------------------------------------------------------- |
| **[Installation](getting-started/installation.md)**          | Install djust and configure Django, Channels, and ASGI          |
| **[Progressive Adoption (WSGI → SSE → WS)](guides/progressive-adoption.md)** | Start on plain Gunicorn WSGI with patched HTTP fallback and upgrade only when needed |
| **[Your First LiveView](getting-started/first-liveview.md)** | Build a reactive counter in minutes                             |
| **[Core Concepts](getting-started/core-concepts.md)**        | Understand the lifecycle, state model, and when to use LiveView |

---

## Core Concepts

Deep dives into how djust works.

|                                               |                                                                   |
| --------------------------------------------- | ----------------------------------------------------------------- |
| **[LiveView](core-concepts/liveview.md)**     | The `LiveView` class — lifecycle hooks, state, navigation, auth   |
| **[Events](core-concepts/events.md)**         | Event binding (`dj-click`, `dj-input`, etc.) and handler patterns |
| **[Components](core-concepts/components.md)** | Stateless and stateful (LiveComponent) component systems          |
| **[Templates](core-concepts/templates.md)**   | Template directives, Django syntax, VDOM keying                   |

---

## Guides

How to build specific features. There are many, and most apps need few: [Core, Extra and Experimental Features](guides/feature-tiers.md) says which to learn first.

### Real-Time Features

|                                                        |                                                           |
| ------------------------------------------------------ | --------------------------------------------------------- |
| **[Streaming](guides/streaming.md)**                   | Real-time partial DOM updates for LLM chat and live feeds |
| **[Declarative Audio](guides/audio.md)** | Opt-in short sound effects without application JavaScript (new in 1.2) |
| **[Streaming Markdown (`{% djust_markdown %}`)](guides/streaming-markdown.md)** | Server-side safe Markdown rendering for streaming LLM output — no client library, no flicker, XSS-safe (v0.7.0) |
| **[Virtual Lists (`dj-virtual`)](guides/virtual-lists.md)** | Render 1000s of items with only the visible window in the DOM (fixed + variable height) |
| **[Flash Messages](guides/flash-messages.md)**         | Transient notifications with `put_flash` (Phoenix-style)  |
| **[Shared Room Clocks](guides/shared-room-clock.md)** | Experimental process-local steps/polls shared by tenant and room |
| **[Presence](guides/presence.md)**                     | Track online users, live cursors, typing indicators       |
| **[Uploads](guides/uploads.md)**                       | Chunked binary file uploads via WebSocket                 |
| **[Paste Events](guides/dj-paste.md)**                 | `dj-paste` — structured clipboard payloads + upload routing |
| **[Declarative UX Attributes](guides/declarative-ux-attrs.md)** | `dj-mutation`, `dj-sticky-scroll`, `dj-track-static` — small attrs that replace custom hooks |
| **[Runtime Layout Switching](guides/layouts.md)** | `self.set_layout(path)` — swap outer layout without losing inner state |
| **[Sticky LiveViews](guides/sticky-liveviews.md)**     | `sticky=True` child LiveViews that survive `live_redirect` — audio players, sidebars, notification centers |
| **[Several LiveViews on One Page](guides/multiple-views.md)** | An eager page view, `dj-lazy` views and a `mount_batch` on one socket, each independently live |
| **[Add a LiveView to an htmx Page](guides/htmx.md)** | One LiveView in an ordinary Django page that uses htmx: setup, who owns which HTML, swaps, `hx-boost` and Back |
| **[Sticky-Child State Persistence](guides/sticky-child-persistence.md)** | What a sticky child keeps across a WebSocket reconnect in 2.0: its declared `persist="server"` fields |
| **[Loading States](guides/loading-states.md)**         | Spinners, skeleton screens, disabled states               |
| **[Islands](guides/islands.md)**                       | Page regions that load their own data and update alone    |

### Client-Side Commands

|                                                        |                                                           |
| ------------------------------------------------------ | --------------------------------------------------------- |
| **[JS Commands](guides/js-commands.md)**               | `show`, `hide`, `toggle`, `add_class`, `transition`, `push`, … — client-side DOM ops with Phoenix LV 1.0 parity |
| **[Official Adapters](guides/official-adapters.md)**   | `DJUST_CONFIG['extensions']` — pre-written morph-safe glue for third-party libraries (`chart` / Chart.js); you bring the library |
| **[Server-Driven UI](guides/server-driven-ui.md)**     | `push_commands()` — the server pushes JS Command chains to the client for immediate execution (ADR-002 Phase 1a) |
| **[Guided Tours](guides/tutorials.md)**                | `TutorialMixin` + `{% tutorial_bubble %}` — declarative guided tours, onboarding flows, and wizards (ADR-002 Phase 1c) |

### Navigation

|                                              |                                                     |
| -------------------------------------------- | --------------------------------------------------- |
| **[Navigation](guides/navigation.md)**             | `live_patch`, `live_redirect`, URL state management           |
| **[Hooks](guides/hooks.md)**                       | Client-side JavaScript lifecycle hooks (sync + async, v0.8.6) |
| **[View Transitions](guides/view-transitions.md)** | `<body dj-view-transitions>` for browser-native cross-fades + shared-element morphs (v0.8.6) |
| **[on_mount Hooks](guides/on-mount-hooks.md)**     | Cross-cutting server-side mount hooks (auth, telemetry, etc.) |
| **[Model Binding](guides/model-binding.md)**       | Two-way `dj-model` data binding                               |
| **[Intent-Based Prefetch (`dj-prefetch`)](guides/prefetch.md)** | Hover / touch prefetch for fast in-app navigation (v0.7.0) |
| **[Activity (`{% dj_activity %}`)](guides/activity.md)** | Pre-rendered hidden panels with preserved state (React 19.2 parity, v0.7.0) |

### Integration

|                                                |                                                           |
| ---------------------------------------------- | --------------------------------------------------------- |
| **[CSS Frameworks](guides/css-frameworks.md)** | Bootstrap, Tailwind, and custom styling                   |
| **[Authentication](guides/authentication.md)** | View-level and handler-level auth with Django permissions |
| **[Multi-Tenant](guides/multi-tenant.md)**     | SaaS architecture with tenant isolation                   |
| **[Migrating from django-tenants](guides/migrating-from-django-tenants.md)** | Schema-per-tenant → row-level `djust.tenants`: data migration, code/settings diffs, rollout, isolation canary |
| **[External Services](guides/services.md)**    | AWS, REST APIs, Redis integration patterns                |
| **[MCP Server](guides/mcp-server.md)**         | AI assistant integration via Model Context Protocol       |
| **[MCP Apps](guides/mcp-apps.md)**             | A live view inside an AI chat (experimental)              |
| **[AI Guardrails](guides/ai-guardrails.md)**   | The checks and tooling that catch an AI assistant's mistakes: what to run, when, and what they miss |
| **[HTTP API](guides/http-api.md)**             | Auto-generated HTTP endpoints + OpenAPI from `@event_handler` (ADR-008) |
| **[Server Functions](guides/server-functions.md)** | `@server_function` + `djust.call()` — same-origin browser RPC without re-render (v0.7.0) |
| **[Admin Widgets (v0.7.0)](guides/admin-widgets.md)** | Per-page LiveView slots on `DjustModelAdmin` + `@admin_action_with_progress` for bulk-action progress pages |

### Operations

|                                          |                                               |
| ---------------------------------------- | --------------------------------------------- |
| **[Deployment](guides/deployment.md)**                    | Deploy to production (uvicorn, nginx, Docker)      |
| **[Progressive Adoption (WSGI → SSE → WS)](guides/progressive-adoption.md)** | Gunicorn + patched HTTP → SSE → WebSockets + Redis + `db_worker` & `djust doctor --prod` |
| **[djust-deploy CLI](guides/djust-deploy.md)**            | Deploy to djustlive.com from the command line      |
| **[What Survives a Second Process](guides/state-survival.md)** | Tested table: what a view keeps across a reconnect, a restart and another process |
| **[The State Store](state/state-store.md)** | Keep saved view state out of the plain session: the sealed store, or your own |
| **[How Often State Is Saved](state/save-frequency.md)** | `DJUST_STATE_SAVE_INTERVAL`: answer a socket turn first, save its state soon after |
| **[Template Cheat Sheet](guides/template-cheatsheet.md)** | Quick reference for all directives and filters     |
| **[PWA](guides/pwa.md)**                                  | Build offline-first Progressive Web Apps           |
| **[Service Worker](guides/service-worker.md)**            | Instant page shell + WebSocket reconnection bridge |
| **[Vendoring third-party JS](guides/vendored-assets.md)** | Declare bundled JS/CSS with `djust_assets.json`, render it with Subresource Integrity |
| **[Scanning a djust app](guides/scanning.md)**            | Publish a CycloneDX SBOM and scan it with Trivy, Syft, grype and OSV-Scanner |
| **[djust Audit](guides/djust-audit.md)** | Security scans, UI rules (X101–X106), and CI audit flags |
| **[AST UI Rules](guides/error-codes.md#ast-ui-rules-x1xx)** | Component and theme suggestions with fixes and suppression |
| **[Error Codes](guides/error-codes.md)**                  | Complete error code reference with fixes           |
| **[Error Overlay (Dev Mode)](guides/error-overlay.md)**   | In-browser Python traceback panel, Next.js-style   |
| **[Type-Safe Template Validation](guides/typecheck.md)**  | `manage.py djust_typecheck` — catch template typos before prod |
| **[Editor Support (`djust lsp`, VS Code & Cursor)](guides/editor-support.md)** | Inline template/handler diagnostics, Go-to-Definition, autocomplete, and VS Code / Cursor extension |
| **[API Stability & Deprecations](guides/api-stability.md)** | What the 1.0 SemVer commitment covers, the deprecation process, and the support window |
| **[Accessibility (ARIA / WCAG)](guides/accessibility.md)** | Built-in component ARIA, the `Y` accessibility system checks, and theming color-contrast WCAG validation |
| **[Hot View Replacement (v0.6.1)](guides/hot-view-replacement.md)** | State-preserving Python reload in dev (React Fast Refresh parity) |
| **[Streaming Initial Render (v0.6.1)](guides/streaming-render.md)** | Flush the page shell before main content — first-paint win vs. Next.js `renderToPipeableStream` |
| **[Bug Capture — Share a Broken Transition (v1.1)](guides/bug-capture.md)** | Encode `state_before` + `state_after` + `vdom_patches` into a URL fragment a teammate can paste back to see exactly what the framework did |

---

## Forms

Real-time form validation and submission with Django Forms.

|                                      |                                                             |
| ------------------------------------ | ----------------------------------------------------------- |
| **[Forms Overview](forms/index.md)** | `dj-submit`, `FormMixin`, real-time validation              |
| **[Forms Guide](guides/forms.md)**   | Full guide with `as_live`, model forms, reset, confirmation |
| **[Ready-Made Views](guides/generic-views.md)** | List, detail, create, update and form pages in a few lines |
| **[Markdown Editor](guides/markdown-editor.md)** | Visual/Markdown editing with native form fields |

---

## State Management

Replace JavaScript state patterns with Python decorators.

|                                                                  |                                                                                 |
| ---------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| **[State Management](state/index.md)**                           | `@debounce`, `@throttle`, `@cache`, `dj-loading` attributes, `DraftModeMixin` |
| **[Tutorial](../state-management/STATE_MANAGEMENT_TUTORIAL.md)** | Step-by-step product search example                                             |
| **[Patterns](../state-management/STATE_MANAGEMENT_PATTERNS.md)** | Best practices and anti-patterns                                                |
| **[Examples](../state-management/STATE_MANAGEMENT_EXAMPLES.md)** | Copy-paste ready code                                                           |

---

## Testing

Test LiveViews without a browser.

|                                       |                                                                                     |
| ------------------------------------- | ----------------------------------------------------------------------------------- |
| **[Testing Guide](testing/index.md)** | `LiveViewTestClient`, `SnapshotTestMixin`, `LiveViewSmokeTest`, `@performance_test` |
| **[Testing LiveViews (v0.5.1 API)](guides/testing.md)** | Phoenix-parity assertions: `assert_push_event`, `assert_patch`, `render_async`, `follow_redirect`, `assert_stream_insert`, `trigger_info` |

---

## Advanced

Internal architecture and advanced patterns.

|                                                        |                                                           |
| ------------------------------------------------------ | --------------------------------------------------------- |
| **[VDOM Architecture](advanced/vdom-architecture.md)** | How the Rust virtual DOM and diffing works                |
| **[Server Push](advanced/server-push.md)**             | Push updates from background tasks and signals            |
| **[Wire Protocol](advanced/wire-protocol.md)**         | The `render` frame, its effects and the protocol version  |
| **[Debug Panel](advanced/debug-panel.md)**             | Built-in developer tooling                                |
| **[Security](advanced/security.md)**                   | XSS prevention, CSRF, permissions, multi-tenant isolation |

---

## API Reference

Complete API documentation.

|                                               |                                                                                                         |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| **[LiveView](api-reference/liveview.md)**     | `on_mount`, `mount()`, `get_context_data()`, `handle_params()`, `handle_info()`, `start_async()`, navigation             |
| **[Decorators](api-reference/decorators.md)** | `@event_handler`, `@debounce`, `@throttle`, `@cache`, `@background`, `@permission_required` |
| **[Components](api-reference/components.md)** | `Component`, `LiveComponent`, built-in components, registry                                             |
| **[Testing](api-reference/testing.md)**       | `LiveViewTestClient`, `SnapshotTestMixin`, `LiveViewSmokeTest`, `@performance_test`                     |

---

## Performance

Rust powers the core rendering engine:

| Operation              | Django | djust  | Speedup         |
| ---------------------- | ------ | ------ | --------------- |
| Template (100 items)   | 2.5ms  | 0.15ms | **16×**         |
| Large list (10k items) | 450ms  | 12ms   | **37×**         |
| VDOM diff              | N/A    | 0.08ms | sub-millisecond |

---

## Migrating

- **[Migrating to djust 2.0](guides/migrating-to-2.0.md)** — explicit state exposure, strict event parameters, and the names and settings 2.0 removes. Do the work one view at a time on 1.3.x, before installing 2.0.
- **[Upgrading to djust 1.3](guides/upgrade-to-1.3.md)** — changes to check when moving from 1.2.x, with diagnostics and code fixes.
- **[Upgrading to djust 1.0](guides/upgrade-to-1.0.md)** — what the 1.0 SemVer commitment means, the deprecated symbols, and the new accessibility checks. 1.0 is a consolidation release — no breaking changes from 0.9.7.
- **[From standalone djust packages](guides/migration-from-standalone-packages.md)** — moving from `pip install djust-auth` / `djust-tenants` / `djust-theming` / `djust-components` / `djust-admin`? Replace with `djust[auth]` / `djust[tenants]` / etc. extras. Mechanical sed script + FAQ included. ([ADR-007](../adr/007-package-taxonomy-and-consolidation.md) Phase 4 — sunset as of v0.6.0.)

---

## Community

- [GitHub](https://github.com/djust-org/djust) — Source, issues, PRs
- [Discord](https://discord.gg/7sPKf3wtp9) — Chat and support
- [Changelog](../../CHANGELOG.md) — What's new
