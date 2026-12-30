---
title: "Progressive Adoption: WSGI to Full Real-Time"
slug: progressive-adoption
section: guides
order: 3
level: beginner
description: "Adopt djust 2.0 incrementally: start on plain Gunicorn WSGI with patched HTTP fallback, then opt into SSE or WebSockets + Redis + db_worker only when you need them."
---

# Progressive Adoption: WSGI → SSE → WebSockets

You do **not** need to migrate an existing Django application to ASGI, WebSockets, or Redis on day one to ship reactive LiveViews.

djust 2.0 serves the **same `LiveView` classes and templates** across three progressive deployment stages. Start on plain Gunicorn WSGI today and move up only when a page genuinely needs server-initiated push or multi-user presence.

| Stage | Infrastructure | Server push (`server_push`, `tick_every`) | Sticky routing | Best for |
| --- | --- | --- | --- | --- |
| **1. Day-1 WSGI (Patched HTTP)** | Existing Gunicorn / uWSGI + Django DB/cache sessions | No (use `dj-poll` for periodic refreshes) | **Not required** | Existing WSGI teams, CRUD tables, filters, modals, forms |
| **2. SSE** | Plain HTTP/HTTPS + unbuffered reverse proxy | **Yes** (`start_async` loading states, `server_push`, `tick_every`) | Required (or single worker) | Dashboards, streaming AI replies behind WebSocket-hostile proxies |
| **3. WebSockets + Redis + `db_worker`** | Uvicorn / Daphne + `channels_redis` + `django_tasks_db` | **Yes** (sub-frame latency + presence + cross-process broadcast) | Not required for broadcasts (Redis fan-out) | Collaborative apps, live presence, high-frequency updates, deploy-surviving background jobs |

---

## Stage 1 — Day-1 WSGI (Gunicorn + Patched HTTP)

In 2.0, the stateless HTTP fallback computes a server-side VDOM diff against the browser's current render (~134 bytes for a typical table-cell update, automatically gzipped for payloads ≥ 200 bytes) with **no ASGI server, no Channels, no Redis, and no sticky routing**. Any Gunicorn worker can handle any request.

### Start a fresh WSGI project

```bash
uvx djust@latest new myapp --template minimal-wsgi
cd myapp
make dev       # Django runserver locally
make serve     # Gunicorn WSGI in production
```

Gunicorn itself serves no static files. The generated `wsgi.py` wraps the application in Django's `StaticFilesHandler`, so the page gets its CSS and djust's client from the same process. An existing project needs the same, or Nginx, a CDN or WhiteNoise in front (see [Production Deployment](deployment.md)): without the client script, a page renders but does not react.

### Add Day-1 WSGI to an existing Django project

1. Install `djust` (no `channels` or `uvicorn` needed):

```bash
pip install djust
```

2. Add `"djust"` to `INSTALLED_APPS`, configure `DjustTemplateBackend`, and opt into HTTP-only mode in `settings.py`:

```python
DJUST_CONFIG = {
    "use_websocket": False,
    "http_fallback_patches": True,
}
SESSION_ENGINE = "django.contrib.sessions.backends.db"
```

When `use_websocket` is `False`, system checks (`djust.C001`, `djust.C002`, `djust.C003`, `djust.C046`) and `djust doctor` treat ASGI, Channels, and Redis as optional rather than errors.

3. Write a standard 2.0 `LiveView` with explicit exposure and `persist="server"` for any state that must survive between stateless POSTs:

```python
from djust import LiveView, state
from djust.decorators import event_handler


class CounterView(LiveView):
    exposure_policy = "explicit"
    login_required = False
    template = "<div dj-root><button dj-click='increment'>{{ count }}</button></div>"

    count = state(0, persist="server")

    @event_handler
    def increment(self):
        self.count += 1

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "count": self.count}
```

See [HTTP-Only Mode](http-only-mode.md#patches-over-the-page-post) for details on digest/shape verification, automatic gzip, and `dj-poll`.

---

## Stage 2 — Add SSE (Server Push Over Plain HTTP)

When a page needs live progress updates from `start_async()`, `tick_every`, or `self.server_push()` — without opening WebSockets — mount djust's SSE endpoints in `urls.py`:

```python
from django.urls import include, path
from djust.sse import sse_urlpatterns

urlpatterns = [
    path("djust/", include(sse_urlpatterns)),
]
```

With `DJUST_CONFIG["use_websocket"] = False`, the client automatically uses `EventSource` against `/djust/sse/<session>/` and falls back to patched page POSTs if `EventSource` is unavailable.

Behind Nginx, disable proxy buffering on the SSE route so events flush immediately:

```nginx
location /djust/sse/ {
    proxy_pass http://app_upstream;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
}
```

Because an SSE stream lives in one worker process, use sticky routing (or a single worker) when running Stage 2.

---

## Stage 3 — WebSockets + Redis + `db_worker`

When you want lowest-latency bidirectional updates, presence, or multi-worker broadcasts across pods:

1. **Serve ASGI with Uvicorn** (removing `"use_websocket": False`) and wrap the WebSocket router in `DjustOriginValidator` (see `asgi.py` generated by `djust new`).
2. **Add Redis for `CHANNEL_LAYERS` with `socket_timeout > 5`** (recommended `20` to clear `channels_redis`'s 5-second `BZPOPMIN` wait under `redis-py` 8+):

```python
import os

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [{"address": os.environ["REDIS_URL"], "socket_timeout": 20}],
        },
    },
}
```

3. **Add `db_worker` for deploy-surviving `@live_task` background jobs** (see [Background Tasks with Progress](live-tasks.md)):

```bash
pip install "djust[tasks]"
python manage.py migrate
python manage.py db_worker
```

```python
TASKS = {
    "default": {"BACKEND": "django_tasks_db.DatabaseBackend"},
}
```

4. **Forward WebSocket and SSL headers** in your reverse proxy and set `SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")` plus `DJUST_ALLOWED_ORIGINS` (or `CSRF_TRUSTED_ORIGINS`). See [Production Deployment](deployment.md) and [Scaling djust](scaling.md).

---

## Pre-Flight Production Audit: `djust doctor --prod`

Before deploying any stage (WSGI, SSE, or WebSockets), run:

```bash
djust doctor --prod
# or inside a Django project:
python manage.py djust_doctor --prod --json
```

`djust doctor --prod` audits:

- `DJUST_CONFIG`, `DEBUG=False`, `SECRET_KEY`, and `LIVEVIEW_ALLOWED_MODULES`
- Redis reachability (channel layers + state backend) and `channels_redis` `socket_timeout`
- `ALLOWED_HOSTS`, `DJUST_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`, and `DJUST_ALLOW_MISSING_ORIGIN`
- Reverse-proxy headers (`SECURE_PROXY_SSL_HEADER`, `USE_X_FORWARDED_HOST`) and ASGI `DjustOriginValidator`
- Content-Security-Policy configuration (`SECURE_CSP` / `django-csp`)
- `SESSION_ENGINE` compatibility with `persist="server"` and `SESSION_COOKIE_SECURE`
- Django Tasks backend and `db_worker` readiness

See [Developer Tools](developer-tools.md#production-readiness-audit-prod) for the full check reference.

---

## Curated 2.0 Starter Kits

Bootstrap any of these patterns directly with `djust new <name> --template <kit>`:

| Template | Stack | What it includes |
| --- | --- | --- |
| `minimal-wsgi` | Pure WSGI (Gunicorn) | Patched HTTP fallback, `persist="server"` state, zero ASGI/Channels/Redis |
| `saas` | ASGI + Redis-ready | Auth (sign in / sign up), workspace isolation, protected `DashboardView`, theming |
| `ai-chat` | ASGI / SSE / HTTP | `start_async()` chat that streams the reply token by token (whole on the HTTP fallback), pluggable provider hook, CSP-safe UI |
| `crud-generic` | ASGI / SSE / HTTP | Ready-made `djust.generic` `LiveListView`, `LiveDetailView`, `LiveCreateView`, `LiveUpdateView` |
