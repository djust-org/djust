---
title: "Core, Extra and Experimental Features"
slug: feature-tiers
section: guides
order: 0.5
level: beginner
description: "Which djust features to learn first, which to pick up when an app needs them, and which may still change."
---

# Core, Extra and Experimental Features

djust has many features, and most apps use few of them. This page sorts them into three groups:

- **Core**: what almost every djust app uses. Learn these first; you can build and ship an app with nothing else.
- **Extra**: each solves one kind of problem. Skip them until you have that problem.
- **Experimental**: may change or go away in a minor release. Try them, and expect to update your code.

The [stability promise](api-stability.md) covers core and extra features alike. "Extra" says how often a feature is needed, not how finished it is.

## Core

| To do this | Read |
|---|---|
| Install djust and write a first view | [Installation](../getting-started/installation.md), [Your First LiveView](../getting-started/first-liveview.md) |
| Understand views, events and templates | [LiveView](../core-concepts/liveview.md), [Events](../core-concepts/events.md), [Templates](../core-concepts/templates.md) |
| Reuse a piece of a page | [Components](../core-concepts/components.md) |
| Keep state, and choose what the browser may see | [State Management](../state/index.md), [Explicit Exposure](../state/explicit-exposure.md) |
| Validate and save a form | [Forms](../forms/index.md) |
| Move between pages and keep the URL right | [Navigation](navigation.md) |
| Show that something is loading | [Loading States](loading-states.md) |
| Decide who may see and do what | [Authentication](authentication.md), [Authorization](authorization.md), [Security](../advanced/security.md) |
| Test a view | [Testing](../testing/index.md) |
| Put it in production | [Deployment](deployment.md), [What Survives a Reconnect](state-survival.md) |

## Extra

### Real-time and shared pages

| When you need | Read |
|---|---|
| Updates sent from a task, a signal or another view | [Server Push](../advanced/server-push.md) |
| A page that updates when the data it shows is saved | [Live Queries](live-queries.md) |
| Updates when Postgres reports a change | [Database Notifications](database-notifications.md) |
| Text or items that arrive bit by bit | [Streaming](streaming.md), [Streaming Markdown](streaming-markdown.md) |
| Who else is on the page | [Presence](presence.md) |

### Bigger pages and lists

| When you need | Read |
|---|---|
| List, record and form pages without writing them | [Ready-Made Views](generic-views.md) |
| Thousands of rows | [Large Lists](large-lists.md), [Virtual Lists](virtual-lists.md) |
| Parts of a page that load and update on their own | [Islands](islands.md) |
| Several views on one page | [Several LiveViews on One Page](multiple-views.md) |
| A view that stays while the page changes | [Sticky LiveViews](sticky-liveviews.md), [their saved state](sticky-child-persistence.md) |
| Hidden panels that keep their state | [Activity](activity.md) |
| A different outer layout without a reload | [Runtime Layout Switching](layouts.md) |

### Input and browser behavior

| When you need | Read |
|---|---|
| File uploads | [Uploads](uploads.md), [Paste Events](dj-paste.md) |
| Inputs bound to fields | [Model Binding](model-binding.md) |
| A Markdown field | [Markdown Editor](markdown-editor.md) |
| Show, hide and animate without a round trip | [JS Commands](js-commands.md), [View Transitions](view-transitions.md) |
| Your own JavaScript, or a JavaScript library | [Hooks](hooks.md), [Official Adapters](official-adapters.md) |
| A client-rendered widget, such as an editor | [Widgets](widgets.md) |
| A click that shows its result before the server answers | [Optimistic Writes](js-commands.md#optimistic-writes) |
| Small behaviors by attribute | [Declarative UX Attributes](declarative-ux-attrs.md) |
| Browser actions started by the server | [Server-Driven UI](server-driven-ui.md), [Guided Tours](tutorials.md) |
| Sounds | [Declarative Audio](audio.md) |
| Links that load before the click | [Prefetch](prefetch.md) |

### Around the app

| When you need | Read |
|---|---|
| Sign-up and sign-in pages | [Accounts](accounts.md) |
| Tenants | [Multi-Tenant](multi-tenant.md) |
| A design system or your own CSS framework | [CSS Frameworks](css-frameworks.md) |
| Live widgets in the Django admin | [Admin Widgets](admin-widgets.md) |
| An HTTP API or calls without a render | [HTTP API](http-api.md), [Server Functions](server-functions.md) |
| Jobs that outlive a deploy or a reload, with progress and cancel | [Background Tasks with Progress](live-tasks.md) |
| Other services | [External Services](services.md) |
| An installable app | [PWA](pwa.md), [Service Worker](service-worker.md) |
| Live parts in a page that uses htmx | [Add a LiveView to an htmx Page](htmx.md) |
| Code that runs around every event | [Turn Middleware](turn-middleware.md), [on_mount Hooks](on-mount-hooks.md) |

### Running and checking

| When you need | Read |
|---|---|
| More users per server | [Scaling](scaling.md), [Scaling Across Cores](scaling-across-cores.md) |
| One render for many viewers of the same page | [Shared Render](shared-render.md) |
| Control over where and when state is saved | [The State Store](../state/state-store.md), [How Often State Is Saved](../state/save-frequency.md) |
| A faster first paint or a smaller client | [Streaming Initial Render](streaming-render.md), [Client Bundle](client-bundle.md) |
| Checks for templates, security and accessibility | [Template Validation](typecheck.md), [Editor Support (LSP)](editor-support.md), [djust Audit](djust-audit.md), [Accessibility](accessibility.md) |
| Help from an AI assistant | [MCP Server](mcp-server.md), [AI Guardrails](ai-guardrails.md) |
| Where the time of a turn goes | [Tracing and Metrics](tracing.md) |
| Debugging tools | [Debug Panel](../advanced/debug-panel.md), [Bug Capture](bug-capture.md) |

## Experimental

| Feature | What may change |
|---|---|
| [LiveViews in AI Chat Apps (MCP Apps)](mcp-apps.md) | The API, and what clients allow. No uploads or navigation yet. |
| [Shared Room Clocks](shared-room-clock.md) | The API. Clocks run inside one process; sharing one between processes is not built. |
