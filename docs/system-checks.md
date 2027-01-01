# djust System Checks Reference

<!-- BEGIN GENERATED check-count: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

Quick reference for all 134 djust system checks — IDs, severities, suppression patterns, and known false positive conditions.

<!-- END GENERATED check-count -->

Run checks with: `python manage.py check --deploy` or `python manage.py djust_check`

---

## Quick-Reference Table

<!-- BEGIN GENERATED check-table: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

| ID | Category | Severity | Summary |
|----|----------|----------|---------|
| C001 | Config | Error | ASGI_APPLICATION not set |
| C002 | Config | Error | CHANNEL_LAYERS not configured |
| C003 | Config | Warning/Info | daphne ordering in INSTALLED_APPS |
| C004 | Config | Error | 'djust' not in INSTALLED_APPS |
| C005 | Config | Warning | WebSocket routes missing AuthMiddlewareStack |
| C010 | Config | Warning | Tailwind CDN in production templates |
| C011 | Config | Info/Warning | Missing compiled Tailwind output.css |
| C012 | Config | Warning | Manual client.js script tag in base template |
| C013 | Config | Warning | Stale collectstatic copy of client.min.js |
| C014 | Config | Warning | Multi-tenant ASGI without TENANT_LIMIT_SET_CALLS |
| C015 | Config | Error | Unknown adapter name in DJUST_CONFIG['extensions'] |
| C016 | Config | Warning | DjangoTemplates listed before DjustTemplateBackend, no DjangoTemplates fallback for admin, or a djust-first entry lacking the admin's context processors |
| C018 | Config | Retired | Retired in 2.0 with the unused `LIVEVIEW_CONFIG` keys it warned about (#3519). Never emitted; the ID is not reused |
| C019 | Config | Error | Unknown DJUST_CONFIG['PRESENCE_BACKEND'] value (the first presence call raises `ImproperlyConfigured`) |
| C020 | Config | Error | `DJUST_SERVER_STATE_MAX_AGE` is not an integer from 1 to 86400 |
| C021 | Config | Error | `DJUST_CONFIG['worker_threads']` is not `None`, `False`, `True`, `"auto"` or an integer >= 0 |
| C022 | Config | Retired | Retired in 2.0 with the legacy parameter policy (#4205); the key itself is refused at startup (#4199). Never emitted; the ID is not reused |
| C023 | Config | Warning | A `channels_redis` core `RedisChannelLayer` host keeps redis-py 8's 5 s `socket_timeout`, which drops idle WebSockets (#3199) |
| C024 | Config | Error | `DJUST_EXPLICIT_STATE_SAVE_TIMEOUT` is not a number of seconds greater than 0 and at most 10 |
| C025 | Config | Error | `DJUST_WS_PATH` is not a path starting with a single `/` (#3186) |
| C026 | Config | Error | `LIVEVIEW_MIDDLEWARE` has an entry that is not an importable `async def mw(turn, next)` (ADR-044) |
| C027 | Config | Retired | Retired in 2.0 with `view_state_in_session`: the setting was not `True` or `False`. Never emitted; the ID is not reused |
| C028 | Config | Error | `DJUST_CONFIG['http_fallback_background_timeout']` is not `None` or a number of seconds greater than 0 |
| C029 | Config | Error | `DJUST_CONFIG['query_budget']` is not `None`, `"off"`, `"warn"` or `"error"` |
| C030 | Config | Error | A view declares `persist="server"` state and `SESSION_ENGINE` cannot hold it |
| C031 | Config | Warning | The session store is a cache only one process can see (`LocMemCache`, `DummyCache`) |
| C032 | Config | Warning | The channel layer is in-memory, so messages never reach another process's sockets |
| C033 | Config | Warning | A view uses presence and the presence backend counts only one process's sockets |
| C034 | Config | Warning | View state is to be saved and `SESSION_ENGINE` cannot hold it, so nothing is saved |
| C035 | Config | Error | `DJUST_AUTOMATIC_STATE` or a view's `automatic_state` is not `True` or `False` |
| C036 | Config | Error | `DJUST_STATE_STORE` does not import or does not name a `ViewStateStore` subclass |
| C037 | Config | Error | The sealed state store has no usable `DJUST_STATE_STORE_KEYS` or `cryptography` is not installed |
| C038 | Config | Error | `DJUST_STATE_STORE_STRICT` is not `True` or `False` |
| C039 | Config | Retired | Retired in 2.0 with `csp_strict_styles`, the second name of `csp_strict`. Never emitted; the ID is not reused |
| C040 | Config | Error | `DJUST_STATE_SAVE_INTERVAL` or a view's `state_save_interval` cannot be used |
| C041 | Config | Info | A state save interval is set while `DJUST_STATE_STORE_STRICT` is on |
| C042 | Config | Info | A model's rows may be changed by the database itself (an unmanaged model, a `DB_*` cascade) while `DJUST_REFRESH_ON_ANY_WRITE` is off |
| C043 | Config | Error | "`DJUST_UNSUPPLIED_NAMES` is not `\"debug\"`, `\"warn\"` or `\"error\"` (#4279)" |
| C044 | Config | Warning | "`inclusion_tag` in a tag library marked `djust_childless` (#4302)" |
| C045 | Config | Retired | Retired in 2.0 when the keys were refused (#4199): `event_parameter_policy`, `reauth_on_event` or `reauth_server_turn_interval` was set. Never emitted; the ID is not reused |
| C046 | Config | Info | The state save interval is on and the channel layer reaches only one process |
| C047 | Config | Warning | A routed LiveView declares persistent state without Django authentication middleware |
| C048 | Config | Warning | Unrecognized top-level DJUST_* setting in Django settings |
| C301 | Config | Retired | Retired in 2.0 with the `service_worker` settings it validated, which never reached the service worker. Never emitted; the ID is not reused |
| C302 | Config | Retired | Retired in 2.0 with the `service_worker` settings it validated, which never reached the service worker. Never emitted; the ID is not reused |
| C303 | Config | Retired | Retired in 2.0 with the `service_worker` settings it validated, which never reached the service worker. Never emitted; the ID is not reused |
| C304 | Config | Warning | Client state with PII-like field names |
| C401 | Config | Warning | Hot View Replacement without watchdog |
| C501 | Config | Retired | Retired in 2.0 with time-travel debugging (#4184): `LIVEVIEW_CONFIG['time_travel_enabled']` was on. Never emitted; the ID is not reused |
| C502 | Config | Retired | Retired in 2.0 with time-travel debugging (#4184): `time_travel_max_events` was not a positive integer. Never emitted; the ID is not reused |
| V001 | LiveView | Warning | LiveView missing template_name attribute |
| V002 | LiveView | Info | LiveView missing mount() method |
| V003 | LiveView | Error | mount() has wrong signature |
| V004 | LiveView | Info | Public method looks like event handler but missing @event_handler |
| V005 | LiveView | Warning | Module not in LIVEVIEW_ALLOWED_MODULES |
| V006 | LiveView | Warning | Service instance assigned in mount() of a class that is not a LiveView — high-confidence subset of V008 |
| V007 | LiveView | Retired | Retired in 1.3 (ADR-037): recommended `**kwargs` on every handler. Never emitted; the ID is not reused |
| V008 | LiveView | Info | Non-primitive type assigned in mount() of a class that is not a LiveView — broader, lower-confidence (skips V006 patterns) |
| V009 | LiveView | Warning | Invalid on_mount hooks |
| V010 | LiveView | Error | TutorialMixin after LiveView in the bases |
| V011 | LiveView | Retired | Retired in 2.0 with `enable_state_snapshot`: a sticky child opted in to state snapshots and its parent did not. Never emitted; the ID is not reused |
| V012 | LiveView | Warning | Sticky child template declares its own dj-view (nested duplicate binding) |
| V013 | LiveView | Warning | HTTP-only setup()/dispatch()/get()/post() override or URLconf wrapper never runs on a WebSocket mount |
| V014 | LiveView | Retired | Retired in 2.0 with time-travel debugging (#4184): a time-travel view had PII-looking fields not in `time_travel_excluded_fields`. Never emitted; the ID is not reused |
| V015 | LiveView | Warning | LIVEVIEW_ALLOWED_MODULES rejects a djust LiveView the URLconf routes (add `"djust"`) |
| V016 | LiveView | Error | Handler declaration that strict dispatch rejects (ADR-036) |
| V017 | LiveView | Retired | Retired in 2.0 with the actor system: async strict event handler on an actor view. Never emitted; the ID is not reused |
| V018 | LiveView | Warning | `@event_handler(params=[...])` disagrees with a strict handler's signature |
| V019 | LiveView | Retired | Retired in 2.0 with the legacy downgrade of `dj-auto-recover` handlers (ADR-036 R1). Never emitted; the ID is not reused |
| V020 | LiveView | Retired | Retired in 2.0 with the actor system: interactive component declared on an actor view. Never emitted; the ID is not reused |
| V021 | LiveView | Info / Warning | A subclass overrides a `@push_handler` method without the marker (Info; still push-only), or gives the override `@event_handler` (Warning; browsers are still refused) |
| V022 | LiveView | Warning | View code assigns an attribute djust's `LiveView` keeps its own state under (`self._streams = ...`) |
| V023 | LiveView | Error | A `params_form` the request path cannot use: not a form class, or a form whose `__init__` needs arguments beyond `data=`; or a `params_form_fallback` that is not `"initial"` or `"fields"` |
| V024 | LiveView | Error | A `query_budget` nothing can enforce: an unknown key, a bool or negative number, a handler named in `events` that the view lacks or that is `async def` / `@background` |
| V025 | LiveView | Warning | A class defines `get_http_status()` while `DJUST_CONFIG['http_status_of_state']` is configured: the override replaces the project-wide map |
| V026 | LiveView | Retired | Retired in 2.0 with the legacy exposure policy (#4204): a legacy view declared a plain component in its class body. Never emitted; the ID is not reused |
| V027 | LiveView | Warning | An explicit view declares a `state()` field named `user` or `perms` (without `render=False`): it replaces `request.user` / the permission proxy in every template the view renders |
| V028 | LiveView | Retired | Retired in 2.0 when the legacy exposure policy was refused (#4199): a class stated `exposure_policy = "legacy"`. Never emitted; the ID is not reused |
| V029 | LiveView | Warning | An explicit view's event handler reads and then changes a `state()` field declared `persist=False`, so the change is not saved between requests |
| V030 | LiveView | Warning | A view or mixin defines or assigns `skip_render`, `rows_changed`, `request_full_render`, `cancel_full_render`, `reset_submitted_form`, `clear_push_events` or `get_theme_state`, or stores a value under any other LiveView method or read-only property, replacing djust's member of that name |
| V031 | LiveView | Error | A `dj-auto-recover` handler takes `_form_values` / `_data_attrs`, or declares `form_values` / `data_attrs` positional-only |
| V032 | LiveView | Retired | Retired in 2.0 when the legacy exposure policy was refused (#4199): a `DjustModelAdmin` widget stated `exposure_policy = "legacy"`. Never emitted; the ID is not reused |
| V033 | LiveView | Retired | Retired in 2.0 with the legacy parameter policy (#4205); strict declaration problems are djust.V016. Never emitted; the ID is not reused |
| V034 | LiveView | Warning | A handler reads `_target`, which a strict client never sends |
| V035 | LiveView | Warning | An explicit-exposure view overrides `_on_sticky_update`, which djust never calls on it |
| V036 | LiveView | Retired | Retired in 2.0 when the spellings were refused (#4199): `parameter_policy="legacy"` or `cancel_async_on_disconnect`. Never emitted; the ID is not reused |
| V037 | LiveView | Warning | A view that sets `sw_cacheable = True` reads the user, the session or persisted state |
| V038 | LiveView | Error | A routed LiveView inherits a state field with a persistence or client grant |
| V039 | LiveView | Warning | A view sets `live_queries` while `DJUST_CONFIG["live_queries"]` is off |
| S001 | Security | Error | mark_safe() with f-string (XSS risk) |
| S002 | Security | Warning | @csrf_exempt without justification comment |
| S003 | Security | Warning | Bare except: pass swallows all exceptions |
| S004 | Security | Warning | DEBUG=True with non-localhost ALLOWED_HOSTS |
| S005 | Security | Warning | LiveView exposes state without authentication |
| S006 | Security | Warning | Tenant isolation is fail-open |
| S007 | Security | Warning | `client_name\|safe` renders an unsanitised upload filename (stored XSS) |
| S008 | Security | Warning | Upload client_name used in a storage path |
| S009 | Security | Warning | View-auth'd LiveView exposes a public `@event_handler` with no per-handler gate |
| S011 | Security | Warning | Inline executable `<script>` inside a `dj-root` with no CSP configured (#1848) |
| S012 | Security | Error | A LiveView the runtime refuses on live transports because access control that only the HTTP request runs is not covered by its declared djust auth: a custom `AccessMixin` subclass's `dispatch()`, a `setup()`/`dispatch()`/`get()`/`post()` override, decorator or URLconf wrapper that checks the user and denies, and unknown decorators and URLconf wrappers. Django's own auth decorators, wrappers and mixins are replayed; the rest is V013 (#14; reallocated from a duplicate S004, #2070) |
| S013 | Security | Warning | A `ModelFormMixin` edit view overrides neither `get_queryset()` nor `has_object_permission()` (ADR-035) |
| S014 | Security | Warning | A `ModelForm` with an editable SECRET-LIKE floor field (`password`, `api_token`, `secret_key`, ...): djust draws it without its stored value, so an unchanged re-post saves it as empty (#3797) |
| S015 | Security | Warning | A model's `get_*()` method or `@property` reads a field its `djust_exclude_fields` hides, so the computed value still carries the excluded data (#3955) |
| T001 | Templates | Warning | Deprecated @click/@input syntax |
| T002 | Templates | Info | Template declares `dj-view` but no `dj-root` (the root is inferred; the page connects) |
| T003 | Templates | Info | wrapper_template uses {% include %} instead of liveview_content |
| T004 | Templates | Warning | document.addEventListener for djust events (use window) |
| T005 | Templates | Warning | dj-view and dj-root on different elements |
| T010 | Templates | Warning | dj-click used for navigation instead of dj-patch |
| T011 | Templates | Warning | Unsupported Django template tags (silently ignored by Rust renderer) |
| T012 | Templates | Warning | Template with dj-* directives but no `dj-root` or `dj-view`, so the page never connects (`dj-root` accepted since #3171; every client directive covered since #3225) |
| T013 | Templates | Warning | dj-view with empty or dynamic value |
| T014 | Templates | Warning | Deprecated data-dj-id attribute |
| T015 | Templates | Retired | Retired in 2.0 with the legacy `data-djust-root` / `data-djust-view` attributes it detected (#3533). Never emitted; the ID is not reused |
| T016 | Templates | Warning | dj-navigate with no LiveView routes |
| T017 | Templates | Warning | dj-view / dj-root on a table-section element (foster-parented to silent garbage) |
| T018 | Templates | Warning | Template references a variable that resolves nowhere (renders blank, no error) |
| T019 | Templates | Warning | An event binding names no browser-callable handler on its owner (ADR-037) |
| T020 | Templates | Warning | An event binding's arguments are missing, unexpected or supplied twice (ADR-037) |
| T021 | Templates | Warning | An event binding's literal value or wire-type hint does not fit the handler (ADR-037) |
| T022 | Templates | Warning | Markup supplies routing context (`view_id` / `component_id`) as an argument (ADR-037) |
| T023 | Templates | Info | T019-T022 were skipped: no usable template engine (none configured, or it could not be built) |
| T024 | Templates | Warning | A template an owner renders reads `is_staff`, `is_superuser` or `password` through a `user` variable; djust never serializes them |
| T025 | Templates | Warning | `dj-view` / `dj-root` on `<html>` or `<head>`: unsupported and ignored, no live view is mounted and the page stays a plain HTTP page (`<body>` is a supported root) |
| T026 | Templates | Warning | Two loaded template libraries register one tag or filter name |
| T027 | Templates | Warning | An explicit-exposure view's template reads a name the view holds as an attribute but does not supply (renders blank, no error), or an `X_count` that 1.x generated from a supplied `X` |
| T028 | Templates | Retired | Retired in 2.0 with the legacy parameter policy (#4205); strict findings are djust.T020 / T021. Never emitted; the ID is not reused |
| T029 | Templates | Warning | Python code emits a `data-*` event argument (strict handlers receive only `dj-value-*`) |
| T030 | Templates | Warning | '`dj-model` inside a custom block tag body is not writable unless listed in `allowed_model_fields`' |
| T031 | Templates | Warning | Invalid browser-local scope, binding, or JS Command |
| T032 | Templates | Warning | Invalid widget declaration or asset registration |
| Q001 | Quality | Info | print() statement found |
| Q002 | Quality | Warning | f-string in logger call |
| Q003 | Quality | Info | console.log without djustDebug guard |
| Q004 | Quality | Warning | One module imports both the interactive and the legacy `DropdownMenu` |
| Q007 | Quality | Warning | Overlapping static_assigns and temporary_assigns |
| Q010 | Quality | Info | Event handler sets nav state without patch() (heuristic) |
| Y001 | Accessibility | Warning | Interactive element (icon-only `<button>`/`<a>`) missing an accessible name |
| Y002 | Accessibility | Warning | `<img>` tag missing an `alt` attribute (WCAG 1.1.1) |
| Y003 | Accessibility | Warning | Form control (`<input>`/`<select>`/`<textarea>`) with no associated label (WCAG 1.3.1 / 3.3.2) |
| Y004 | Accessibility | Warning | Positive `tabindex` value — a focus-order anti-pattern (WCAG 2.4.3) |
| Y005 | Accessibility | Warning | `role="img"` element or inline `<svg>` with no accessible name (WCAG 1.1.1) |
| Y006 | Accessibility | Warning | Legend item with no text — series told apart by colour alone (WCAG 1.4.1) |
| B001 | Vendored Assets | Error | Manifest unparseable or fails schema |
| B002 | Vendored Assets | Error | Package purl missing `@version`, or missing a license |
| B003 | Vendored Assets | Error | Vendored file not found by staticfiles finders |
| B004 | Vendored Assets | Error | Vendored file's hash doesn't match its manifest integrity |
| B005 | Vendored Assets | Error | External asset declared without `DJUST_ALLOW_EXTERNAL_ASSETS` |
| B006 | Vendored Assets | Error | External asset without integrity |
| B007 | Vendored Assets | Error | `requires_assets` names an undeclared asset |
| B008 | Vendored Assets | Error | A manifest or SBOM file would be collected as a static file (startup only when `collectstatic` isn't djust's; otherwise `--deploy` and djust's `collectstatic`) |
| B009 | Vendored Assets | Warning | A declaration shadows another (override, both sources named) |
| B010 | Vendored Assets | Warning | Undeclared external origin (`<script src="http…">`) in a template, not listed in `DJUST_ALLOWED_EXTERNAL_ORIGINS` |
| B011 | Vendored Assets | Warning | `DJUST_SBOM_PATH` not set (`--deploy` only) |
| B012 | Vendored Assets | Error | `DJUST_SBOM_PATH` resolves inside a served directory |
| B013 | Vendored Assets | Error | `djust` after `django.contrib.staticfiles`, SBOM set but won't be written (`--deploy` only) |
| B014 | Vendored Assets | Error | On-disk SBOM missing or its digest no longer matches declared assets (`--deploy` only) |

<!-- END GENERATED check-table -->

---

## Suppression Patterns

**Global suppression** (in `settings.py`):
```python
SILENCED_SYSTEM_CHECKS = ["djust.S005", "djust.V001"]
```

**Inline suppression** (Python — on the specific line):
```python
self.route_map = get_route_map_script()  # noqa: V008
```

**Inline suppression** (Django templates):
```html
{# noqa: T011 #}
```

**Inline suppression** (JavaScript):
```js
console.log("debug info"); // noqa: Q003
```

---

## Configuration Checks (C)

<!-- BEGIN GENERATED check-sections:C: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### C001 — ASGI_APPLICATION not set
- **Severity**: Error
- **Method**: Runtime (settings inspection)
- **What it detects**: `settings.ASGI_APPLICATION` is missing or None
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C001"]`
- **False positives**: None known; required for WebSocket support

### C002 — CHANNEL_LAYERS not configured
- **Severity**: Error
- **Method**: Runtime (settings inspection)
- **What it detects**: `settings.CHANNEL_LAYERS` is empty or missing
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C002"]`
- **False positives**: None known; required for live updates

### C003 — daphne ordering in INSTALLED_APPS
- **Severity**: Warning/Info
- **Method**: Runtime (settings inspection)
- **What it detects**: `daphne` is not listed before `django.contrib.staticfiles` in `INSTALLED_APPS`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C003"]`
- **False positives**: Projects not using daphne as the ASGI server (e.g. uvicorn)
- **Note**: djust does not install daphne; projects that use it install `djust[daphne]`

### C004 — 'djust' not in INSTALLED_APPS
- **Severity**: Error
- **Method**: Runtime (settings inspection)
- **What it detects**: `djust` is absent from `INSTALLED_APPS`
- **Suppression**: Cannot be suppressed meaningfully — fix the config
- **False positives**: None

### C005 — WebSocket routes missing AuthMiddlewareStack
- **Severity**: Warning
- **Method**: AST (routing config inspection)
- **What it detects**: WebSocket URL patterns not wrapped in `AuthMiddlewareStack`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C005"]`
- **False positives**: Intentionally public WebSocket endpoints (e.g. anonymous chat)

### C010 — Tailwind CDN in production templates
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: Tailwind CDN `<script>` tag in templates (slow; not suitable for production)
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C010"]`
- **False positives**: None; CDN use in production is always a concern

### C011 — Missing compiled Tailwind output.css
- **Severity**: Info/Warning
- **Method**: Filesystem check
- **What it detects**: `STATICFILES_DIRS` references a Tailwind `output.css` that does not exist on disk
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C011"]`
- **False positives**: CI environments before asset compilation; fresh checkouts before running the Tailwind build

### C012 — Manual client.js script tag
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: Hardcoded `<script src="...client.js">` tag; djust injects this automatically via middleware
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.C012"]`
- **False positives**: None; the manual tag is always redundant when djust middleware is active

### C020 — Invalid `DJUST_SERVER_STATE_MAX_AGE`
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_SERVER_STATE_MAX_AGE` is set but is not an `int` from 1 to 86400. The setting is the restore lifetime, in seconds, of ADR-038 explicit server-state envelopes (default 3600). With an invalid value, explicit views fail closed: they cannot load or save server state.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C020"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C020"]` (the runtime still fails closed)
- **False positives**: None

### C021 — Invalid `DJUST_CONFIG['worker_threads']`
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_CONFIG['worker_threads']` is set to something other than `None`, `False`, `True`, `"auto"` or an integer >= 0. The setting opts WebSocket sessions into a pinned worker pool (#3074). At runtime an invalid value is logged and treated as off, so every session keeps sharing one thread.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C021"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C021"]`
- **False positives**: None

### C023 — channels_redis socket timeout at redis-py 8's default
- **Severity**: Warning
- **Method**: Settings inspection plus the installed `redis` distribution's version (read from package metadata; redis is never imported). When a `BACKEND` is not the core layer's exact path, the check imports `channels_redis.core` and that backend's module to test for a subclass; an import failure means the layer is not checked
- **What it detects**: a `CHANNEL_LAYERS` entry uses `channels_redis.core.RedisChannelLayer` (or a subclass of it), redis-py 8 or later is installed, and at least one host does not set `socket_timeout` above 5 s (or `None`). redis-py 8 lowered the default `socket_timeout` to 5 s, the same as the layer's `BZPOPMIN` timeout, so an idle consumer's read times out and its WebSocket closes every few seconds (django/channels_redis#422). The check reads the timeout the way `redis.ConnectionPool.from_url` does: a `?socket_timeout=` in the URL (a URL host or a dict's `address`) overrides the dict's `socket_timeout` key, and a bare URL, a `(host, port)` tuple or an omitted `hosts` get the 5 s default. 20 is recommended (#3210): anything just above 5 s leaves little headroom for network and event-loop latency, and 20 still fails a dead connection quickly. Any value above 5 works; higher values only detect a dead connection more slowly. `None` passes the check but is not recommended: a half-open TCP connection then hangs on read until TCP keepalive notices. Settings shapes channels_redis itself rejects (a non-dict `CONFIG`, a non-list `hosts`) are skipped rather than reported. The pub/sub layer is not checked.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C023"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C023"]`
- **False positives**: None known. A backend path that cannot be imported at check time is not checked, so a subclass in such a module is missed; pinning `redis<8` also silences the check

### C024 — Invalid `DJUST_EXPLICIT_STATE_SAVE_TIMEOUT`
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_EXPLICIT_STATE_SAVE_TIMEOUT` is set but is not an `int` or `float` greater than 0 and at most 10 (booleans, strings, NaN and infinity are rejected). The setting is how long, in seconds, an ADR-038 explicit turn waits for its state save, counted from when the save starts running (#3200). At runtime an invalid value falls back to the 2 s default.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C024"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C024"]` (the runtime still uses the default)
- **False positives**: None

### C025 — Invalid `DJUST_WS_PATH`
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_WS_PATH` is set to something other than a path starting with a single `/` (for example `"ws/live/"`, `"//host/ws/"` or `"wss://host/ws/"`). `{% djust_client_config %}` emits the setting as the WebSocket path; the client honors only a root-relative path, so it ignores any other value with a `console.warn` and connects to `/ws/live/` instead (#3186).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C025"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C025"]`
- **False positives**: None

### C026 — Invalid `LIVEVIEW_MIDDLEWARE`
- **Severity**: Error
- **Method**: Settings inspection (imports each entry)
- **What it detects**: `LIVEVIEW_MIDDLEWARE` is not a list of dotted-path strings, an entry cannot be imported, or an entry is not an `async def mw(turn, next)` callable (sync middleware is not supported). The turn-middleware chain (ADR-044) is built on the first turn, so without this check every turn would fail at runtime with `ImproperlyConfigured`.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C026"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C026"]` (turns still fail at runtime)
- **False positives**: None

### C027 — Retired
- **Retired in**: 2.0 (`view_state_in_session` was removed)
- **What it did**: reported a `LIVEVIEW_CONFIG['view_state_in_session']` (or `DJUST_CONFIG`) value that was not a bool
- **Why it was retired**: no view state is kept in the session any more, so the setting has nothing to switch. A project that still sets it is refused with `ImproperlyConfigured` at startup. See [Nothing of the view is kept in the session](website/guides/http-only-mode.md#nothing-of-the-view-is-kept-in-the-session)
- **Migration**: remove `"C027"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C028 — Invalid `http_fallback_background_timeout`
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_CONFIG['http_fallback_background_timeout']` is set to something other than `None` or a number of seconds greater than 0 and at most `threading.TIMEOUT_MAX` (about 9.2e9), such as `"30"`, `0`, `True`, `float("nan")` or `1e10`. Any other value is read as no deadline, so the page-POST fallback keeps waiting for a `start_async` task that never returns. See [Deadline](website/guides/http-only-mode.md#what-the-page-post-fallback-keeps-between-events).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C028"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C028"]` (the runtime still applies no deadline)
- **False positives**: None

### C029 — Invalid `query_budget` mode
- **Severity**: Error
- **Method**: Settings inspection
- **What it detects**: `DJUST_CONFIG['query_budget']` is set to something other than `None`, `"off"`, `"warn"` or `"error"`, such as `True`, `"WARN"`, `1` or `"errors"`. The request path never fails over it: it reads the value as `"warn"` and logs that once, so a project that meant `"error"` would not learn it otherwise. See [Per-view query budgets](website/testing/index.md#per-view-query-budgets).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C029"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C029"]` (the runtime still reads it as `"warn"`)
- **False positives**: None

### C030 — Server state with an unsupported session engine
- **Severity**: Error
- **Method**: Settings inspection and declared `state()` fields
- **What it detects**: A LiveView declares `state(..., persist="server")` and `SESSION_ENGINE` is neither one of `django.contrib.sessions.backends.db`, `cached_db`, `cache` or `file` nor an engine whose `SessionStore` subclasses one of theirs (for example `signed_cookies`, or a store built on none of them). Server state is kept in a server-side session, so every request of such a view fails; at runtime it is refused with `UnsupportedSessionEngine`, which names the supported engines (#4092).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C030"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C030"]`
- **False positives**: None. The engine is judged by the `SessionStore` class it resolves to, as the runtime judges the request's session, so a module that re-exports a supported store, or subclasses one, is accepted (#4128).

### C031 — Session store local to one process
- **Severity**: Warning
- **Method**: Settings inspection (`SESSION_ENGINE`, `SESSION_CACHE_ALIAS`, `CACHES`)
- **What it detects**: `SESSION_ENGINE` is `django.contrib.sessions.backends.cache` or `cached_db` (or an engine whose `SessionStore` subclasses one of theirs) and the cache it uses is `LocMemCache` (or `DummyCache`). djust keeps view state in the session, so with more than one process a request or socket served by another process does not find the session (`cache`) or reads a stale copy (`cached_db`), and the view mounts fresh. Reported only with `DEBUG = False` for `LocMemCache`: a development server is one process, where the local cache works. A `DummyCache` stores nothing, so the `cache` engine loses every session even with one process; it is reported in development too (#4103).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C031"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C031"]` (for a site that runs as one process)
- **False positives**: A deployment that runs exactly one process. The `file` engine is not reported: whether its directory is shared cannot be seen from settings.

### C032 — In-memory channel layer
- **Severity**: Warning
- **Method**: Settings inspection (`CHANNEL_LAYERS['default']['BACKEND']`)
- **What it detects**: The default channel layer is `channels.layers.InMemoryChannelLayer`, `djust.layers.InMemoryChannelLayer` or `djust.layers.MultiLoopInMemoryChannelLayer`. `push_to_view()`, broadcasts, presence updates and `db_notify` travel over the layer, which then delivers only within one process: with several processes they never reach a socket another process holds, and nothing fails. Reported only with `DEBUG = False` (#4104).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C032"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C032"]` (for a site that runs as one process)
- **False positives**: A deployment that runs exactly one process.

### C033 — Presence counted per process
- **Severity**: Warning
- **Method**: Settings inspection (`DJUST_CONFIG['PRESENCE_BACKEND']`) and LiveView classes using `PresenceMixin`
- **What it detects**: A LiveView uses `PresenceMixin` while the presence backend is `memory` (the default) or `tenant_memory`. Each process then counts only the sockets it holds, so with several processes every process shows its own users online. Reported only with `DEBUG = False` (#4104).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C033"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C033"]` (for a site that runs as one process)
- **False positives**: A deployment that runs exactly one process.

### C034 — Saved view state with an unsupported session engine
- **Severity**: Warning
- **Method**: Settings inspection (`SESSION_ENGINE`, `DJUST_AUTOMATIC_STATE`) and each LiveView's `automatic_state`
- **What it detects**: At least one LiveView's state is to be saved between requests (the default) while `SESSION_ENGINE` is neither `django.contrib.sessions.backends.db`, `cached_db`, `cache` or `file` nor an engine whose `SessionStore` subclasses one of theirs. Nothing is saved then: every page-POST fallback request runs `mount()` again and a reconnect starts from `mount()` (#4128).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C034"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C034"]`
- **False positives**: None. A project that wants nothing saved says so with `DJUST_AUTOMATIC_STATE = False`, which also silences the check.

### C035 — Saved-state switch is not a bool
- **Severity**: Error
- **Method**: Settings inspection (`DJUST_AUTOMATIC_STATE`) and each LiveView's `automatic_state`
- **What it detects**: `DJUST_AUTOMATIC_STATE` is set to something other than `True` or `False`, or a LiveView's `automatic_state` is something other than `True`, `False` or `None`. Any such value is read as off: the state of the views it covers is not saved between requests (#4128).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C035"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C035"]`
- **False positives**: None.

### C036 — State store cannot be used
- **Severity**: Error
- **Method**: Settings inspection (`DJUST_STATE_STORE`)
- **What it detects**: `DJUST_STATE_STORE` is set to a dotted path that cannot be imported, to something that is not a `djust.state_store.ViewStateStore` subclass, or to a store whose constructor raises. Until it is fixed no view state is saved between requests; it is never written to the session in the clear instead (#4132).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C036"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C036"]`
- **False positives**: None.

### C037 — Sealed state store cannot seal
- **Severity**: Error
- **Method**: Settings inspection (`DJUST_STATE_STORE`, `DJUST_STATE_STORE_KEYS`) and an import of `cryptography`
- **What it detects**: `DJUST_STATE_STORE` names `djust.state_store.SealedSessionViewStateStore` and either the `cryptography` package is not installed, or `DJUST_STATE_STORE_KEYS` is missing, empty, or holds a key that is not 32 bytes (or their base64 text). Until it is fixed no view state is saved between requests: djust never falls back to `SECRET_KEY` or to unsealed state in the session (#4132).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C037"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C037"]`
- **False positives**: A `DJUST_STATE_STORE_KEYS` callable that cannot return keys while system checks run (it is called once by this check).

### C038 — State-store strict setting is not a bool
- **Severity**: Error
- **Method**: Settings inspection (`DJUST_STATE_STORE_STRICT`)
- **What it detects**: `DJUST_STATE_STORE_STRICT` is set to something other than `True` or `False`. Only `True` is strict, so a value such as `1` or `"true"` would be read as not strict: an event whose state the store could not take would be served unsaved instead of refused (#4132).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C038"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C038"]`
- **False positives**: None.

### C039 — Retired
- **Retired in**: 2.0
- **What it did**: reported `csp_strict` and `csp_strict_styles` set to different values
- **Why it was retired**: `csp_strict` is the only name; a project that still sets the other one is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C039"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C040 — State save interval cannot be used
- **Severity**: Error
- **Method**: Settings inspection (`DJUST_STATE_SAVE_INTERVAL`) and the `state_save_interval` class attribute of every project LiveView
- **What it detects**: The interval is not `0` or a number of seconds from 0.5 to 60, or it exceeds half of `DJUST_SERVER_STATE_MAX_AGE` (a live page's saved state is rewritten at half its lifetime, which a longer interval would skip). At run time such a value is read as `0`: every turn's state is saved before its reply. Only a value that is set is checked: unset, the interval is 2 seconds (read as `0`, without a report, where `DJUST_SERVER_STATE_MAX_AGE` is under 4 seconds).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C040"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C040"]`
- **False positives**: None.

### C041 — State save interval has no effect under a strict store
- **Severity**: Info
- **Method**: Settings inspection (`DJUST_STATE_STORE_STRICT`, `DJUST_STATE_SAVE_INTERVAL`) and the `state_save_interval` class attribute of every project LiveView
- **What it detects**: `DJUST_STATE_STORE_STRICT` is `True` and a non-zero interval is set explicitly (the 2-second default alone is not reported: strict simply saves every turn before its reply). Strict refuses a turn whose state cannot be stored, a promise about every turn, so every turn is saved before its reply and the interval has no effect.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C041"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C041"]`
- **False positives**: None: the interval is ignored as reported.

### C042 — the database may change rows djust does not see written
- **Severity**: Info
- **Method**: Model inspection (`Meta.managed`, the `on_delete` of every relation) and the `DJUST_REFRESH_ON_ANY_WRITE` setting
- **What it detects**: a model with `Meta.managed = False` (a database view, a table another system owns) or a relation whose `on_delete` is named `DB_*` (the database performs it), while `DJUST_REFRESH_ON_ANY_WRITE` is off. After a step of a view writes, djust re-reads what the view holds only when the written table is one the view read (#4112). A change the database makes by itself (a trigger, a cascade, a view over the written table) is not a statement djust sees, so a view holding those rows keeps showing them as they were.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C042"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C042"]`
- **False positives**: an unmanaged model whose rows change only through your own Django statements (then the refresh is exact and the message can be suppressed). A trigger on a managed table is not detected.

### C043 — Invalid `DJUST_UNSUPPLIED_NAMES`
- **Severity**: Error
- **Method**: Settings inspection (`django.conf.settings.DJUST_UNSUPPLIED_NAMES`)
- **What it detects**: `DJUST_UNSUPPLIED_NAMES` is set to something other than `"debug"`, `"warn"` or `"error"` (matched case-insensitively). At render time an invalid value is logged once at ERROR level and behaves as `"debug"`, so the strictness the setting was meant to add is silently off. An absent setting is the `"debug"` default and never reports.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C043"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C043"]`
- **False positives**: None

### C044 — Inclusion tag in a `djust_childless` library
- **Severity**: Warning
- **Method**: Tag library inspection (DEBUG only; resolves every installed tag library)
- **What it detects**: a tag library that sets `register.djust_childless = True`, or is listed in `DJUST_CONFIG['childless_tag_libraries']`, and also registers a tag built with `Library.inclusion_tag`. The page-shell scan reads the page's own templates and does not follow the template an inclusion tag renders, so a `{% live_render %}` inside it would not be registered.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C044"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C044"]`
- **False positives**: An inclusion template that never mounts a child view; suppress the check once you have confirmed that.

### C045 — Retired
- **Retired in**: 2.0 (the keys were refused, #4199)
- **What it did**: warned when `LIVEVIEW_CONFIG` or `DJUST_CONFIG` set `event_parameter_policy`, `reauth_on_event` or `reauth_server_turn_interval`, ahead of their removal
- **Why it was retired**: djust now refuses each of those keys with `ImproperlyConfigured` at startup, naming the replacement, so a warning has nothing left to report
- **Migration**: remove `"C045"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C046 — A reconnect cannot ask another process to save
- **Severity**: Info
- **Method**: Settings inspection (`DJUST_STATE_SAVE_INTERVAL`, default 2 seconds, and `CHANNEL_LAYERS['default']['BACKEND']`), with `DEBUG` off
- **What it detects**: The save interval is on and `CHANNEL_LAYERS['default']` is missing or an in-memory layer. A reconnect whose stored state is behind what the page showed asks the tab's old connection to save first: directly when that connection is in the same process, through the channel layer otherwise. An in-memory layer does not reach another process, so a reconnect that lands on another worker restores the last save, up to one interval behind, and the old connection's later save is refused as superseded.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["C046"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.C046"]`
- **False positives**: A site that runs one process. The number of processes cannot be read from settings, so this is information only.

### C047 — Persisted state needs a request user
- **Severity**: Warning
- **Method**: Inspect the exposure contracts of concrete URL-routed views and the configured middleware.
- **What it detects**: A view declares server or client persistence and `MIDDLEWARE` holds neither Django's `AuthenticationMiddleware` nor a subclass of it. Binding saved state to a visitor requires `request.user` even on a public page.
- **False positives**: Custom authentication middleware that does not subclass `AuthenticationMiddleware` may already supply the required user. After verifying that it handles both authenticated and anonymous requests, silence `djust.C047`.

### C048 — Unrecognized top-level `DJUST_*` setting
- **Severity**: Warning
- **Method**: Inspect uppercase `DJUST_*` attributes on `django.conf.settings` against `DJUST_CONFIG`, djust's registered top-level `DJUST_*` settings (`djust._config_keys.TOP_LEVEL_SETTINGS`), and the removed-settings table.
- **What it detects**: A top-level `DJUST_*` setting that djust does not read — a typo (such as `DJUST_ALLOWED_ORIGNS`), a `DJUST_CONFIG` key placed at the top level (`DJUST_LIVE_QUERIES`), or an unknown setting using the `DJUST_` prefix.
- **False positives**: An application-specific setting named with the `DJUST_` prefix will trigger this warning. Rename it outside the `DJUST_` prefix, or silence `djust.C048`.

### C301 — Retired
- **Retired in**: 2.0
- **What it did**: refused a `vdom_cache_ttl_seconds` that was not positive
- **Why it was retired**: djust never used the setting, so the `service_worker` dictionary is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C301"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C302 — Retired
- **Retired in**: 2.0
- **What it did**: refused a `vdom_cache_max_entries` below 1
- **Why it was retired**: djust never used the setting, so the `service_worker` dictionary is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C302"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C303 — Retired
- **Retired in**: 2.0
- **What it did**: noted that `vdom_cache_enabled` was `False`
- **Why it was retired**: djust never used the setting, so the `service_worker` dictionary is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C303"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C501 — Retired
- **Retired in**: 2.0 (time-travel debugging was removed, #4184)
- **What it did**: noted, under `DEBUG`, that `LIVEVIEW_CONFIG['time_travel_enabled']` was on
- **Why it was retired**: time-travel debugging and its config keys were removed. A project that still sets the key is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C501"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### C502 — Retired
- **Retired in**: 2.0 (time-travel debugging was removed, #4184)
- **What it did**: reported a `LIVEVIEW_CONFIG['time_travel_max_events']` that was not a positive integer
- **Why it was retired**: time-travel debugging and its config keys were removed. A project that still sets the key is refused with `ImproperlyConfigured` at startup
- **Migration**: remove `"C502"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

<!-- END GENERATED check-sections:C -->

---

## LiveView Checks (V)

### Abstract base LiveView classes

A common pattern is to define an abstract base view that subclasses extend for shared boilerplate — common mount logic, authorisation rules, helper methods. The base typically has no `template_name` and is never mounted directly. Mark such classes with `abstract = True`:

```python
from djust import LiveView

class BaseLiveView(LiveView):
    """Abstract base — provides shared mount + auth boilerplate."""
    abstract = True   # skip V001 / V005 / V002 / V003 / V004 / Q007
    login_required = True

    def mount(self, request, **kwargs):
        # Shared mount steps for all child views
        ...

class DashboardView(BaseLiveView):
    template_name = "dashboard.html"
    # Concrete view — V001/V005 still apply normally
```

Semantics (mirrors Django's `Meta.abstract` for models):
- `abstract = True` skips the per-class V/Q system checks for that class only.
- The marker is **not** inherited. Subclasses are validated as concrete unless they also redeclare `abstract = True`.
- Setting `abstract = False` explicitly is the same as not setting it — the class is concrete.

Added in v1.0.0 (#1605). The older mechanism (`SILENCED_SYSTEM_CHECKS` / `DJUST_CONFIG['suppress_checks']`) still works and is the right choice if you want to suppress a check **globally** across all classes rather than mark a specific class as abstract.

<!-- BEGIN GENERATED check-sections:V: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### V001 — LiveView missing template_name
- **Severity**: Warning
- **Method**: Runtime (class inspection)
- **What it detects**: A LiveView subclass has no `template_name` attribute
- **Suppression** (any of):
  - `abstract = True` class attribute on the LiveView subclass — preferred for abstract base classes (skips all per-class V/Q checks for that class only; not inherited). See [Abstract base LiveView classes](#abstract-base-liveview-classes) below.
  - `DJUST_CONFIG = {"suppress_checks": ["V001"]}` — global, matches the C003-style mechanism (fixed in #1604)
  - `SILENCED_SYSTEM_CHECKS = ["djust.V001"]` — Django's own global suppression
  - `# noqa: V001` on the class — per-class inline
- **False positives**: Abstract base classes that are never rendered directly — use `abstract = True` (the per-class opt-out is intent-revealing and doesn't require modifying settings)

### V002 — LiveView missing mount() method
- **Severity**: Info
- **Method**: Runtime (class inspection)
- **What it detects**: A LiveView subclass does not define `mount()` (and no class below `LiveView` in its MRO does), and declares no `state()` fields
- **Suppression** (any of):
  - `abstract = True` class attribute on the LiveView subclass (skips all per-class checks)
  - `DJUST_CONFIG = {"suppress_checks": ["V002"]}` — global (fixed in #1607)
  - `SILENCED_SYSTEM_CHECKS = ["djust.V002"]`
- **False positives**: Views that require no state initialisation. A view that declares any `state()` field, on itself or a parent mixin, is skipped (#4233)

### V003 — mount() has wrong signature
- **Severity**: Error
- **Method**: Runtime (introspection)
- **What it detects**: `mount()` signature does not include `request` as the second positional parameter; the valid signature is `mount(self, request, **kwargs)`
- **Suppression** (any of):
  - Fix the signature (the real fix)
  - `abstract = True` class attribute on an abstract base
  - `DJUST_CONFIG = {"suppress_checks": ["V003"]}` — global (fixed in #1607)
  - `SILENCED_SYSTEM_CHECKS = ["djust.V003"]`
- **False positives**: None

### V004 — Public method looks like event handler but missing @event_handler
- **Severity**: Info
- **Method**: Class inspection (method name heuristic — `on_*`, `toggle_*`, `submit_*` and similar prefixes)
- **What it detects**: Public methods whose names match the event-handler naming pattern but lack the `@event_handler` decorator
- **Suppression** (any of):
  - `abstract = True` class attribute on an abstract base
  - `DJUST_CONFIG = {"suppress_checks": ["V004"]}` — global (fixed in #1607)
  - `SILENCED_SYSTEM_CHECKS = ["djust.V004"]`
- **Not flagged**:
  - Methods marked `@push_handler`, under any name, including an unmarked override of a marked method. The marker means only server push calls the method, and V004's fix would make it a browser event target.
  - `handle_*` methods. `server_push` may call an undecorated `handle_*` method, and leaving it undecorated keeps it unreachable from browsers under the default `strict` mode. Adding `@event_handler` or a `_` prefix would break that (#3002).
  - The framework's own lifecycle names (`mount`, `handle_params`, `handle_info`, `handle_tick`, …).

### V005 — Module not in LIVEVIEW_ALLOWED_MODULES
- **Severity**: Warning
- **Method**: Runtime (settings inspection)
- **What it detects**: A LiveView class is discovered in a module not listed in `LIVEVIEW_ALLOWED_MODULES`
- **Suppression** (any of):
  - Add the module to `LIVEVIEW_ALLOWED_MODULES` (the real fix)
  - `abstract = True` class attribute on an abstract base — see [Abstract base LiveView classes](#abstract-base-liveview-classes) below
  - `DJUST_CONFIG = {"suppress_checks": ["V005"]}` — global (fixed in #1604)
  - `SILENCED_SYSTEM_CHECKS = ["djust.V005"]`
- **False positives**: Newly created view modules not yet added to the allowlist; abstract base classes that are never mounted directly

### V006 — Service instance assigned in mount() (AST)
- **Severity**: Warning
- **Method**: AST (inspects assignments in `mount()`)
- **What it detects**: `self.X = SomeService()` pattern — service objects are not JSON-serialisable and cannot survive WebSocket reconnects. Matches class names containing "Service", "Client", "Session", "API", or "Connection" (case-insensitive)
- **Relationship to V008**: V006 is the high-confidence subset of V008. Both detect non-serialisable state in `mount()`, but V006 fires at **Warning** level for well-known service patterns while V008 fires at **Info** level for everything else. They are deliberately non-overlapping — V008 skips any assignment already caught by V006
- **Scope**: classes that are not LiveViews. A LiveView never serialises a plain attribute (template context, the session, `get_state()` and snapshots read only declared state), so `self.service = PaymentService()` is fine there and V006 skips it. An imported LiveView is skipped; a class that is not imported is skipped only when its own body says `exposure_policy = "explicit"` (#4032, #4204)
- **Suppression**: `# noqa: V006` inline on the assignment
- **False positives**: Objects whose class name contains "Service", "Client", "Session", "API", or "Connection" but are actually lightweight and serialisable

### V007 — Retired
- **Retired in**: 1.3 (ADR-037 D3)
- **What it did**: warned when an `@event_handler` did not accept `**kwargs`
- **Why it was retired**: a closed signature is encouraged, not suspicious. A catch-all hides misspelled parameters. The template binding checks report known missing and unexpected arguments instead
- **Migration**: remove `"V007"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V008 — Non-primitive type assigned in mount() (AST)
- **Severity**: Info
- **Method**: AST (inspects the RHS expression of assignments in `mount()`)
- **What it detects**: `self.X = some_function()` where the assigned value appears to be non-primitive (not a literal int/str/bool/None/list/dict) and is not already caught by V006
- **Relationship to V006**: V008 is the broader, lower-confidence counterpart to V006. V006 covers high-confidence service patterns at **Warning** level; V008 catches all remaining non-primitive assignments at **Info** level. V008 explicitly skips assignments matching V006's keyword patterns to avoid duplicate messages
- **Scope**: the same as V006: classes that are not LiveViews; a LiveView never serialises a plain attribute (#4032, #4204)
- **Suppression**: `# noqa: V008` inline on the assignment
- **False positives**: Functions with primitive return-type annotations (e.g. `-> str`, `-> int`) are excluded since PR #398. Other functions returning serialisable types (e.g. dataclasses) may still trigger V008 — suppress with `# noqa: V008`

### V011 — Retired
- **Retired in**: 2.0 (`enable_state_snapshot` was removed)
- **What it did**: warned when a view embedded as a sticky child set `enable_state_snapshot = True` and the parent that embedded it did not, so the child's state was not restored on a reconnect
- **Why it was retired**: `enable_state_snapshot` no longer exists. A view that still sets it is refused with `ImproperlyConfigured`, when the class is created and again on the mount path. An explicit sticky child keeps its declared `state(..., persist="server")` fields with no opt-in on the parent
- **Migration**: remove `"V011"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V012 — Sticky child declares its own `dj-view`
- **Severity**: Warning
- **Method**: Runtime (walks `LiveView` subclasses with `sticky = True`, scans each one's template root)
- **What it detects**: A sticky-child view (`sticky = True`, embedded via `{% live_render ... sticky=True %}`) whose own template root carries a `dj-view` attribute (on any element, not only a `<div>`, since #2892). The `live_render` wrapper already emits `<div dj-view dj-sticky-view="<id>" ...>`, so the child's own `dj-view` nests a **duplicate** binding inside the wrapper — the child's client-side mount breaks and its events silently don't bind.
- **Why it's subtle**: normal page views *require* `dj-view="<path>"` on their root to be mountable, so authors (and code-generating agents) reasonably add it everywhere — including sticky children, where it's wrong.
- **Fix**: remove `dj-view` from the sticky child's root element; the wrapper provides it. See the [sticky LiveViews guide](website/guides/sticky-liveviews.md#v012-system-check).
- **False positives**: none on normal page views — only `sticky = True` views are inspected. A `dj-view` appearing only inside a `{% comment %}` block (e.g. documenting the wrapper) is ignored (comments are stripped before scanning).
- **Suppression**: `DJUST_CONFIG = {'suppress_checks': ['V012']}`
- Added in v1.0.5-3 (#1803)

### V013 — HTTP-only dispatch()/get()/post() override never runs on a WebSocket mount
- **Severity**: Warning
- **Method**: Runtime (walks every registered `LiveView`'s `__mro__`)
- **What it detects**: An ancestor class in a `LiveView`'s MRO — the view class itself, or an earlier mixin — defines `setup()`, `dispatch()`, `get()`, or `post()` in its own `__dict__`. The WebSocket mount path calls `view_instance.mount(request, **kwargs)` directly; it never calls `dispatch()`/`get()`/`post()`. Any setup logic hooked there (tenant resolution, rate limiting, custom auth, request-scoped state) silently never runs for a WS-mounted view. Downstream symptom pattern: `self._tenant = None` in handlers, empty querysets, writes that no-op.
- **Fix**: move the setup logic into `mount(self, request, **kwargs)` so it runs on every transport. For auth/tenant-family logic specifically, see `djust.auth.core.run_pre_mount_auth` — the canonical pre-mount hook every live mount path (WebSocket, SSE, runtime) already calls.
- **Decorators and access checks**: when an override is a `@method_decorator` wrapper, the message adds that djust replays Django's own auth decorators there and refuses a decorator whose code checks the user; any other decorator does not run on live transports. When the override (or a decorator on it) is code djust refuses, the message says so and names it (`djust.S012` is the Error for project code); when it only reads the user, the message names it as code live transports do not run.
- **URLconf wrappers**: a separate message names a URLconf wrapper around the view's `as_view()` that djust refuses or does not run (Django's auth wrappers are replayed and not reported), and another names a route whose wrapper does not use `functools.wraps`: djust cannot read such a wrapper, so live transports do not run it.
- **False positives**: none expected on ordinary user mixins. Ancestors in `django.*` (e.g. `django.views.generic.base.View`, and `django.contrib.auth.mixins.{LoginRequiredMixin,PermissionRequiredMixin,UserPassesTestMixin}` — replayed on the WS/SSE mount path via `isinstance()` in `djust.auth.core._check_django_access_mixins`; a project's own `AccessMixin` subclass is not exempt, see `S012`) and `djust.*` (an app or package named `djust_*` is not excluded; djust-auth's `LoginRequiredLiveViewMixin` is, since it is read as `login_required = True`) (djust's own mixins, e.g. `djust.tenants.mixin.TenantMixin`, which is independently reconciled with the WS path via `run_pre_mount_auth`'s `_ensure_tenant()` hook) are excluded, as are djust-tenants' `djust_tenants.mixin.TenantMixin` / `TenantScopedMixin` (an explicit allowlist, for the same reason).
- **Suppression**: `abstract = True` on the LiveView class, `DJUST_CONFIG = {'suppress_checks': ['V013']}`, or `SILENCED_SYSTEM_CHECKS = ["djust.V013"]`
- Added in v1.1.0 (#2059)

### V014 — Retired
- **Retired in**: 2.0 (time-travel debugging was removed, #4184)
- **What it did**: warned when a view with `time_travel_enabled = True` had model or form fields whose names looked like PII and were not listed in `time_travel_excluded_fields`, because the debug panel's bug-capture Share button turned its recorded state into a shareable blob
- **Why it was retired**: the time-travel buffer, the Share button that read it and `time_travel_excluded_fields` were removed. A view that still sets `time_travel_enabled` or `time_travel_excluded_fields` is refused with `ImproperlyConfigured` when the class is created
- **Migration**: remove `"V014"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V016 — Handler declaration that strict dispatch rejects
- **Severity**: Error
- **Method**: Runtime (walks user `LiveView` and `LiveComponent` subclasses; compiles each `@event_handler` / `@server_function` contract with the same cached resolver dispatch uses, without constructing a view or running a handler)
- **What it detects**, for every handler:
  - an annotation that cannot be resolved: a misspelled name, a name imported only under `if TYPE_CHECKING:`, or a name that exists only in another class. Deferred annotations (`from __future__ import annotations`, quoted forward references) resolve against the defining class body first, then the module, as eager evaluation would. Classes defined inside a function body are not reachable by qualified name, so their class-body names cannot be resolved;
  - an unsupported type or shape (`dict` without `[str, T]`, unions other than `Optional[T]`, bare `list`, `Annotated`, `set`, ...). Supported: `str`, `int`, `float`, `bool`, `Decimal`, `UUID`, `date`, `Optional[T]`, `list[T]`, `dict[str, T]` and explicit `Any`;
  - a named parameter without an annotation (use `Any` for unchecked input; unannotated `*args` / `**kwargs` are an intentional open contract);
  - a keyword-capable parameter named `view_id` or `component_id`, or starting with `_`. Transports strip those routing keys before validation, so the parameter could never receive an application value (ADR-036 D5). Positional-only parameters may use any name;
  - an ADR-034 output-subscription callback (staged) whose payload annotation the strict contract does not support. The source `component` is framework-supplied and not checked as a payload parameter.
- **Reporting**: one message per declaration, under the declaring class when it is itself checked, otherwise under its first user with `(declared as ...)`.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V016"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V016"]` (dispatch still rejects the events)
- **False positives**: None: the check and dispatch share one compiled contract.

### V017 — Retired
- **Retired in**: 2.0 (the actor system was removed)
- **What it did**: reported a strict-policy `async def` event handler on a `use_actors = True` view, which actor dispatch rejected before the handler ran
- **Why it was retired**: `use_actors` no longer exists. A view that still sets it is refused with `ImproperlyConfigured`, when the class is created and again on the mount path
- **Migration**: remove `"V017"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V018 — `params=` disagrees with a strict handler's signature
- **Severity**: Warning
- **Method**: Runtime (decorator metadata compared with the compiled strict contract)
- **What it detects**: `@event_handler(params=[...])` names a different set of parameters from the strict handler's signature. Under the strict policy the signature is the contract; the explicit list is ignored by validation and misleads tooling that reads it.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V018"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V018"]`

### V019 — Retired
- **Retired in**: 2.0 (#4178)
- **What it did**: warned that a `dj-auto-recover` handler declaring `parameter_policy="strict"` would still run under the legacy policy, because recovery delivered its values as `_form_values` / `_data_attrs` (ADR-036 decision R1)
- **Why it was retired**: recovery handlers are no longer forced to the legacy policy. A strict handler declares `form_values: dict[str, Any]` and `data_attrs: dict[str, str]`, and `djust.V031` reports a handler that still reads the 1.x names
- **Migration**: remove `"V019"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V020 — Retired
- **Retired in**: 2.0 (the actor system was removed)
- **What it did**: reported a `use_actors = True` view that declared an interactive component from `djust.components.interactive`
- **Why it was retired**: `use_actors` no longer exists. A view that still sets it is refused with `ImproperlyConfigured`, when the class is created and again on the mount path
- **Migration**: remove `"V020"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V021 — Override of a `@push_handler` method
- **Severity**: Info; Warning when the override carries `@event_handler`
- **Method**: Runtime (class inspection; nothing is constructed or mounted)
- **What it detects**: a LiveView class whose effective definition of a method name is not marked, while another class in its MRO (a base or mixin) defines the same name with `@push_handler`. That covers an override and the multiple-inheritance case where one base's unmarked or `@event_handler` method comes first in the MRO and another base's marked method comes later. The marker is inherited by method name, so the override is still refused to browsers; the check makes that visible. With `@event_handler` on the override it is a Warning: the decorator cannot make the name browser-callable, so the event handler is dead code.
- **Fix**: add `@push_handler` to the override. For the Warning, remove `@event_handler`, or rename the method if a browser should call it.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V021"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V021"]`

### V023 — `params_form` the request path cannot use
- **Severity**: Error
- **Method**: Runtime (class inspection; no view is constructed and no form is instantiated)
- **What it detects**: a LiveView whose `params_form` (read from the class, so an inherited declaration counts) will fail on the first request. djust binds the URL's query parameters with `form_class(data=...)` and nothing else, so two declarations fail there: a `params_form` that is not a Django form class (a dotted-path string, a form instance, another class) raises `ImproperlyConfigured`, and a form whose `__init__` requires another argument (a user, a queryset, a tenant) or cannot take `data=` raises `TypeError`. The verdicts are the request path's own (`djust._internal.transport.params_form.form_class_problem` and `construction_problem`), so every failure visible in the signature is judged as the request path judges it. It reads signatures only: it does not instantiate the form, so an `__init__` that raises, a positional-only `data` (`__init__(self, data=None, /, **kw)`) that the form's own `super().__init__` then rejects, or a lazy object wrapping a form class passes the check and still fails on the first request. A signature that cannot be read is not reported.
- **Also detects**: a view that declares a `params_form` and a `params_form_fallback` (also read from the class) that is not `"initial"` or `"fields"` (`djust._internal.transport.params_form.fallback_problem`). The request path reads it on every request of such a view and raises `ImproperlyConfigured`, so a typo such as `"field"` never silently keeps the default. A view with no `params_form` never reads the attribute and is not reported. Reported as a second message when both declarations are wrong.
- **Fix**: set `params_form` to a form class, and `params_form_fallback` to `"initial"` or `"fields"`; give every other `__init__` argument a default, or read it from the view in `handle_params()` instead.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V023"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V023"]`

### V024 — Invalid `query_budget`
- **Severity**: Error
- **Method**: Runtime (class inspection; no view is constructed)
- **What it detects**: a LiveView whose `query_budget` (read from the class) is a declaration nothing can enforce: a dict key other than `mount`, `render`, `event`, `events`; a `bool`, a non-int, a negative number or one over 1,000,000; an `events` that is not a `{handler: n}` dict; a handler named in `events` that the view does not have; or one that a budget cannot be enforced on, an `async def` handler (it runs on the event loop) or a `@background` handler (its work runs later, in `start_async`). The verdict is `djust._internal.transport.query_budget.declared_budget`, the one reader that `LiveViewSmokeTest`, the run-time meter and `djust_audit` also use: the smoke test raises `ValueError` on the same declaration, the run-time meter logs it once and measures nothing, and `djust_audit` lists it as invalid.
- **Fix**: use an int, or a dict with those keys; name only synchronous `@event_handler` methods of the view in `events`.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V024"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V024"]`

### V025 — `get_http_status()` overridden under a project-wide status map
- **Severity**: Warning
- **Method**: Runtime (class inspection; no view is constructed). Silent unless `DJUST_CONFIG['http_status_of_state']` holds a map.
- **What it detects**: a class that defines `get_http_status()` itself, reported once for the class whose body holds the method, wherever the views that use it inherit it from (a view, an abstract base or a mixin). The default `get_http_status()` is what reads the project-wide map, so an override replaces the map for every view that uses it, which is how per-view copies of the same status logic creep back. djust's own classes are not reported.
- **Fix**: delete the override and set `self.state` to a state the map names; or, for a real special case, have the override call `super().get_http_status()` first so the map still applies. It is a Warning because an override can be right (a status that is not a function of one state), and the check cannot see a `super()` call.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V025"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V025"]`
- **False positives**: an override that calls `super().get_http_status()`

### V026 — Retired
- **Retired in**: 2.0 (the legacy exposure policy was refused, #4199, #4204)
- **What it did**: warned when a legacy-exposure view declared a plain `Component` in its class body, one object shared by every session of the worker that a legacy view rendered for every user
- **Why it was retired**: every view is explicit, and an explicit view refuses a class-level plain component when the class is created and on mount (#4045)
- **Migration**: remove `"V026"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V027 — declared `state()` field named `user` or `perms`
- **Severity**: Warning
- **Method**: Runtime (class inspection; no view is constructed).
- **What it detects**: an explicit view that declares `user = state(...)` or `perms = state(...)` without `render=False`. A declared field is template context (#4050), and view context wins over Django's context processors, so the field replaces `request.user` or the permission proxy in every template the view renders, including base templates that test it for authorization (`{% if user.is_staff %}`). Reported once, on the class that declares the field. Other context-processor names (`messages`, `debug`, `LANGUAGE_CODE`) are shadowed the same way and are not reported. Legacy views are not checked: their attribute walk shadowed these names in 1.x too. With `DEBUG = True`, djust also logs one warning per view class (logger `djust.exposure`) when it renders such a shadow.
- **Fix**: rename the field (`selected_user`), or declare it `state(..., render=False)` if no template reads it.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V027"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V027"]`

### V028 — Retired
- **Retired in**: 2.0 (the legacy exposure policy was refused, #4199)
- **What it did**: warned when an application class stated `exposure_policy = "legacy"`, which was deprecated
- **Why it was retired**: a class that states `exposure_policy = "legacy"` now raises `ImproperlyConfigured` when it is created, naming the replacement; `python manage.py djust_exposure_inventory --fix` still reads such code
- **Migration**: remove `"V028"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V029 — a handler changes a `persist=False` field a later event reads
- **Severity**: Warning
- **Method**: Runtime (class inspection and the handlers' source). It builds one bare `LiveView()` to list djust's own instance attributes; no application view is constructed.
- **What it detects**: an `@event_handler` or `@action` of an explicit view that reads the old value of a `state()` field declared `persist=False` and then changes it (`self.count += 1`, `self.x = f(self.x)`, `self.items.append(...)`). A view's state is saved server-side between requests: its public attributes, the `_private` attributes `mount()` creates, and its `state()` fields. A field declared `persist=False` is the one thing the author kept out, so on the HTTP fallback and after a reconnect it starts from its default again and the change is lost, with no error; within one WebSocket connection it is kept. Not reported: every attribute and field that is saved, a `persist=False` field a handler only replaces, keys of `temporary_assigns`, djust's own attributes, and legacy views. A value that is not saved because it cannot be (a queryset, the request's user, an arbitrary object) is not found by this check: the `djust.automatic_state` logger names it at run time, and `mount()` runs again on the next request to re-create it. Only the handlers' own bodies are read. Reported once per class and field, on the class whose handler changes it.
- **Fix**: remove `persist=False` from the field, or stop reading its old value in a later event.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V029"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V029"]`

### V030 — a view attribute replaces one of djust's view methods
- **Severity**: Warning
- **Method**: Runtime (class inspection and the source of the classes' methods).
- **What it detects**: a LiveView, or a mixin of one, that defines one of `skip_render`, `rows_changed`, `request_full_render`, `cancel_full_render`, `reset_submitted_form`, `clear_push_events` or `get_theme_state` (#4129) in its class body, or assigns `self.<name>` in one of its methods. The attribute replaces djust's method with no error: if it is an `@event_handler`, a client can call it, and the view's own `self.skip_render()` runs the handler instead of skipping the render. Since #4360 it also reports a plain value stored under the name of any other method or setter-less property of djust's `LiveView` classes: `self._pending = []` in `mount()` hid `CommandsMixin._pending()`, so `assert_push_event` saw nothing queued and the 1.x `_pending_push_events` property raised `TypeError`. A `def` of such a name is an override and is not reported. Reported once per class and name, on the class that defines it. djust's own classes are not checked.
- **Fix**: rename the attribute.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V030"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V030"]`

### V031 — a `dj-auto-recover` handler that cannot receive its values
- **Severity**: Error
- **Method**: Runtime. Only a LiveView handler a `dj-auto-recover` in the view's template can target is checked (the template scan follows `{% include %}` and `{% extends %}`); recovery events reach the page's view, so a LiveComponent handler never is. A handler a literal `dj-auto-recover="name"` names is reported when it declares a `_form_values` / `_data_attrs` parameter, reads either name in its source (`kwargs.get("_form_values")`), or declares `form_values` / `data_attrs` positional-only. A computed `dj-auto-recover="{{ handler }}"` cannot be resolved, so for it a handler is reported only when it declares or reads the `_` names. Each handler declaration is reported once, however many views it serves. A `_` parameter on any other handler is `djust.V016`'s reserved name.
- **What it detects**: a recovery handler written for the 1.x `_form_values` / `_data_attrs` envelope. The browser sends the values as `form_values` and `data_attrs`, and only to a handler that declares them; the `_` names are never sent and cannot be declared. A handler that declares `form_values` / `data_attrs` positional-only (before a `/`) cannot be filled by name; the event is refused.
- **Fix**: `def restore(self, form_values: dict[str, Any], data_attrs: dict[str, str])`. Declare only the dictionary you use.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V031"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V031"]`

### V032 — Retired
- **Retired in**: 2.0 (the legacy exposure policy was refused, #4199)
- **What it did**: reported a `change_list_widgets` or `change_form_widgets` entry whose class stated `exposure_policy = "legacy"`, which the explicit admin pages could not embed
- **Why it was retired**: such a widget class can no longer be created: it raises `ImproperlyConfigured` when the class statement runs
- **Migration**: remove `"V032"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V034 — a handler reads `_target`
- **Severity**: Warning
- **Method**: Runtime (class inspection; nothing constructed).
- **What it detects**: a handler that reads the string `"_target"` from its source (`kwargs.get("_target")`). Only the removed 1.x legacy parameter policy sent `_target`; the client sends `field` for `dj-input`, `dj-change`, `dj-blur` and `dj-focus`. A `_target` parameter is a `djust.V016` error and is not repeated here.
- **Fix**: declare `field: str = ""` instead. A `dj-submit` handler receives the pressed submit button as one of its form fields (its `name=value`).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V034"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V034"]`

### V035 — an explicit sticky child overrides `_on_sticky_update`
- **Severity**: Warning
- **Method**: Runtime (class inspection; nothing constructed).
- **What it detects**: a `LiveView` that overrides `_on_sticky_update` and does not name `sticky_update_inputs`. As a sticky child it is remounted whenever a `{% live_render %}` input changes, so the hook is never called (it ran only on djust 1.3). Reported once, under the class that defines the hook.
- **Fix**: name the inputs the hook takes with `sticky_update_inputs = ("title",)` (a change to those reuses the child and calls the hook), or delete the hook and read the inputs in `mount()`.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V035"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V035"]`

### V036 — Retired
- **Retired in**: 2.0 (the spellings were refused, #4199)
- **What it did**: warned about a `LiveView` that set `cancel_async_on_disconnect`, or an `@event_handler` / `@server_function` with `parameter_policy="legacy"`, ahead of their removal
- **Why it was retired**: `cancel_async_on_disconnect = True` now raises `ImproperlyConfigured` when the class is created, and `parameter_policy="legacy"` when the decorator applies, each naming the replacement
- **Migration**: remove `"V036"` from `suppress_checks`, `SILENCED_SYSTEM_CHECKS` and `# noqa` comments at your convenience; they now have no effect. The ID is never reused

### V037 — `sw_cacheable = True` on a view that is not the same for every visitor
- **Severity**: Warning
- **Method**: Runtime (class inspection of every application `LiveView`; nothing is constructed) plus a scan of the view's source and template text.
- **What it detects**: a view whose class sets `sw_cacheable = True` (#4176) and whose own code reads `request.user` or `request.session`, whose template reads `request.user`, `request.session`, `user.is_authenticated`, `user.is_anonymous` or `perms.`, that declares a `state()` field with `persist="server"` or `persist="client"`, or that sets `login_required` / `permission_required`. The opt-in service worker would keep that page's HTML in its VDOM and shell caches, and serve it to whoever opens the URL in that browser. It also reports a value other than `True` or `False` (`sw_cacheable = "yes"`): only `True` opts a page in, so the page stays uncacheable. Reads made through a helper, a mixin outside the project or a context processor are not seen.
- **Fix**: remove `sw_cacheable = True`, or stop reading the user, the session and persisted state in this view.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["V037"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.V037"]` if the read cannot change the HTML.

### V038 — Inherited exposure grant
- **Severity**: Error
- **Method**: Compile the exposure contract of each concrete URL-routed LiveView.
- **What it detects**: A base class or mixin grants persistence or client access to a state field. The concrete view must declare its own permissions. Render-only fields can be inherited.
- **Fix**: Redeclare the named field on the concrete view with only the permissions it needs.

### V039 — Live queries are not turned on
- **Severity**: Warning
- **Method**: Read `live_queries` from the class body of each LiveView, and the `DJUST_CONFIG["live_queries"]` setting.
- **What it detects**: A view that sets `live_queries` in a project whose `DJUST_CONFIG["live_queries"]` setting is missing or false. No write is reported, so the page never refreshes by itself.
- **Fix**: Set `DJUST_CONFIG["live_queries"] = True` for every process that writes the data, or remove `live_queries` from the view.

<!-- END GENERATED check-sections:V -->

---

## Security Checks (S)

<!-- BEGIN GENERATED check-sections:S: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### S001 — mark_safe() with f-string (XSS risk)
- **Severity**: Error
- **Method**: AST
- **What it detects**: `mark_safe(f"...")` — interpolated content bypasses Django's HTML escaping
- **Suppression**: Do not suppress; fix the code. Use `format_html()` or pre-escape variables with `escape()` then concatenate.
- **False positives**: None (the pattern is always dangerous)

### S002 — @csrf_exempt without justification comment
- **Severity**: Warning
- **Method**: AST
- **What it detects**: `@csrf_exempt` decorator without an adjacent comment explaining the justification
- **Suppression**: Add a comment, or `SILENCED_SYSTEM_CHECKS = ["djust.S002"]`
- **False positives**: Legitimate exemptions (webhooks, public APIs) that already have comments alongside the decorator

### S003 — Bare except: pass
- **Severity**: Warning
- **Method**: AST
- **What it detects**: `except: pass` — silently swallows all exceptions including `KeyboardInterrupt` and `SystemExit`
- **Suppression**: `# noqa: S003` inline or `SILENCED_SYSTEM_CHECKS = ["djust.S003"]`
- **False positives**: Intentional fire-and-forget patterns in non-critical paths

### S004 — DEBUG=True with non-localhost ALLOWED_HOSTS
- **Severity**: Warning
- **Method**: Runtime (settings inspection)
- **What it detects**: `DEBUG=True` and `ALLOWED_HOSTS` contains entries other than `localhost` / `127.0.0.1`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.S004"]`
- **False positives**: Local dev environments using custom hostnames (e.g. `myapp.local`)
- **Note (#2070)**: Before this fix, `S004` was ALSO used by a second,
  unrelated check ("LiveView gates auth via dispatch()", see `S012`
  below) — suppressing `djust.S004` silently suppressed both. That check
  has been reallocated to `djust.S012`; `S004` now refers exclusively to
  this DEBUG/ALLOWED_HOSTS check.

### S005 — LiveView exposes state without authentication
- **Severity**: Warning
- **Method**: AST/Runtime (inspects LiveView for auth checks in `mount()`)
- **What it detects**: LiveView `mount()` does not check `request.user.is_authenticated`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.S005"]`
- **False positives**: Intentionally public views (anonymous landing pages, public dashboards)

### S007 — `client_name|safe` renders an unsanitised upload filename
- **Severity**: Warning
- **Method**: Template scan (regex over template files)
- **What it detects**: `{{ <expr>.client_name|safe }}` (whitespace around `|` is
  tolerated). An upload entry's `client_name` is the attacker-controlled
  original filename, stored without sanitisation. `|safe` disables Django's
  auto-escaping, so a `<script>`-bearing filename renders as live HTML —
  a stored-XSS vector.
- **Fix**: Remove `|safe` (auto-escaping is the safe default), or sanitise the
  value first with `django.utils.html.escape()`.
- **Suppression**: `DJUST_CONFIG = {'suppress_checks': ['S007']}` (or
  `'djust.S007'`) — only when the rendered value is pre-sanitised.
- **False positives**: A `client_name` value that has already been sanitised
  server-side before reaching the template.

### S009 — Event handler needs per-handler authorization
- **Severity**: Warning
- **Method**: AST (LiveView class + decorator walk)
- **What it detects**: A LiveView that declares **view-level** authorization
  (a truthy `login_required` / `permission_required` class attribute, a
  `check_permissions()` override, a Django/djust `AccessMixin`-family base such
  as `LoginRequiredMixin` / `PermissionRequiredMixin`, or an auth-gated
  `dispatch`) **and** exposes a **public** `@event_handler` / `@action` method
  with **no per-handler gate** (`@permission_required`) and no class-level
  `check_handler_permission()` override. View-level auth only runs at mount; a
  user who passes it can call any public handler. If a sensitive handler needs
  finer authorization, the mount gate alone is not enough.
- **Fix**: Add `@permission_required("app.perm")` above `@event_handler` on the
  sensitive handler, add a `check_handler_permission()` override that inspects
  the event, or rename the method with a leading `_` if it is not a
  client-callable handler.
- **Suppression**: `# noqa: S009` on the handler (its `def` or its decorator
  line), or `DJUST_CONFIG = {'suppress_checks': ['S009']}` when the view-level
  auth is sufficient for every handler.
- **False positives**: Conservative by design — private (`_`-prefixed) handlers
  and read-only-looking handlers (`load_` / `get_` / `list_` / `search_` / …)
  are exempt, and a falsy `login_required = False` does not count as view auth.
- **Decorator resolution** (#3093): the per-handler gate is recognised by what
  it binds to, following the module's imports — `permission_required as
  require_permission`, `decorators.permission_required(...)` and
  `djust.decorators.permission_required(...)` all count. Django's
  `permission_required`, and a different djust decorator imported as
  `permission_required`, do not. Anything the check cannot decide falls back to
  matching the name `permission_required`: a project's own wrapper, a relative
  or star import, a name bound twice at module level (a `try`/`except` import
  fallback), or a module that is not already loaded. Only module-level imports
  count, and the check never imports the code it scans.

### S011 — Inline `<script>` inside a `dj-root` without a CSP
- **Severity**: Warning
- **Method**: Template scan (regex + dj-root subtree balancing)
- **What it detects**: An inline executable `<script>` placed **inside a real
  `dj-root` / `dj-view` subtree** when no Content-Security-Policy is configured
  (no django-csp middleware, no `CONTENT_SECURITY_POLICY` / `CSP_*` /
  `SECURE_CSP*` setting). This is the #1848 class: morphdom does **not**
  re-execute `<script>` tags it inserts/re-creates, so an inline script inside
  the dj-root silently never runs after the WS-mount morph — and a strict CSP
  would block it regardless.
- **Fix**: Move page JS into a static module (served from `static/`, registered
  on `DOMContentLoaded` + a `MutationObserver` for morph-managed regions), or
  into a base-template block rendered **after** the dj-root `</div>` (e.g.
  `{% block extra_scripts %}`). If the inline script is intentional, add a CSP
  nonce (`nonce="{{ request.csp_nonce }}"` with django-csp) or place it outside
  the dj-root.
- **Suppression**: `{# noqa: S011 #}` on the script line, or
  `DJUST_CONFIG = {'suppress_checks': ['S011']}`.
- **False positives**: Low by construction — external `<script src>`,
  nonce-bearing scripts, and data blocks (`type="application/json"` /
  `"text/template"` / …) are skipped, `<pre>`/`<code>` example markup is
  ignored, and a script **after** the dj-root closes (the recommended pattern)
  is not flagged.

> **Note**: `S010` (rate-limit-presence) is intentionally not shipped as a
> default-on check — it is advisory/opt-in only (high false-positive risk).

### S012 — LiveView gates auth via dispatch() (reallocated from S004, #2070)
- **Severity**: Error
- **Method**: Runtime (walks every discovered `LiveView`'s `__mro__` and the
  URLconf, with the same predicate `check_view_auth` uses) and AST (the class
  bodies of LiveViews the runtime scan could not import)
- **What it detects**: A LiveView defined in the project that the runtime
  **refuses** on live transports (the WebSocket/SSE mount, events, the HTTP
  POST event fallback, the API and embedded children) until it declares djust
  auth that covers its access control, because that access control lives
  where only Django's HTTP request runs it:
  - a `dispatch()` defined on a custom `AccessMixin` subclass;
  - a `setup()`/`dispatch()`/`get()`/`post()` override (outside Django and
    `djust` / `djust.*`; an app or package named `djust_*` is inspected) that
    checks the user (any attribute of it: `is_staff`, `groups`, a role,
    `getattr(user, ...)`) and denies by any means: it raises (`PermissionDenied`,
    `Http404`, anything else), calls `handle_no_permission()` /
    `redirect_to_login()`, returns a redirect, an error response or a page of
    its own (`render(...)`, `HttpResponse(...)`), or calls
    `get_object_or_404()`, also under an import alias;
  - a decorator on one of those methods (also under another decorator
    stacked above `@method_decorator`, or one a project decorator returns),
    or a URL pattern's wrapper around `as_view()`, whose code checks the user;
  - a decorator or URLconf wrapper that is neither Django's nor djust's
    (refused on this release line, which fails closed);
  - (AST, classes not imported at check time) `@method_decorator(<auth>,
    name="dispatch")` with an auth decorator other than Django's four, or a
    `dispatch()` body that checks the user and denies.

  Not reported here: Django's `login_required`, `staff_member_required`,
  `user_passes_test(...)` and `permission_required(...)` (applied with
  `@method_decorator`, wrapped around `as_view()` in the URLconf or by an
  `as_view()` override, or inside another package's decorator built on
  `user_passes_test`) and Django's `LoginRequiredMixin` /
  `PermissionRequiredMixin` / `UserPassesTestMixin`, all replayed on live
  transports; and code the runtime does not refuse (an override that only
  reads the user), which `djust.V013` reports as a warning, as it does a
  refused view defined by an installed package. A declared `login_required`
  covers only a gate that reads `is_authenticated` / `is_anonymous` alone;
  anything else needs `permission_required` or `check_permissions()` (the
  message's fix names `login_required` only for a login-only gate). A view is reported once, by the runtime scan when it
  can import the class.
- **Fix**: Express the rule as djust's `login_required = True` /
  `permission_required = ...` class attributes or a `check_permissions(self,
  request)` method (honored on every transport). `login_required = False`
  is not a declaration; a public view that keeps an unknown decorator defines
  `check_permissions()` returning `True`.
- **Suppression**: `# noqa: S012` on the decorator or the `def dispatch`
  line for the AST scan (like `S001`-`S003` in the same module, it does not
  consult `DJUST_CONFIG['suppress_checks']`); the runtime scan honours
  `DJUST_CONFIG = {'suppress_checks': ['S012']}`. Suppressing the check does
  not change the runtime refusal or replay. Or
  `SILENCED_SYSTEM_CHECKS = ["djust.S012"]` in settings (honored by
  `python manage.py check`; note `python manage.py djust_check` does not
  currently filter on Django's `is_silenced()`).
- **False positives**: A plain Django `View` (not a `LiveView` subclass)
  with a decorated `dispatch()` is correct HTTP-only usage and is not
  flagged; a `dispatch()` override that does no auth work is not flagged.
- **Migration note**: This check was originally shipped as `djust.S004`
  (PR #154, finding #14) and collided with the pre-existing `djust.S004`
  ("DEBUG=True with non-localhost ALLOWED_HOSTS", configuration.py) —
  suppressing one silently suppressed both. #2070 reallocated this check to
  `S012`; `S004` now refers ONLY to the DEBUG/ALLOWED_HOSTS check. If you
  suppressed `djust.S004` (via `# noqa: S004` or `SILENCED_SYSTEM_CHECKS`)
  specifically to silence the dispatch-auth warning, update the suppression
  to `djust.S012`.

### S013 — Edit view neither scopes nor authorizes its object
- **Severity**: Warning
- **Method**: Class inspection of imported `djust.forms.ModelFormMixin` views
  (nothing is mounted or queried)
- **What it detects**: A `ModelFormMixin` view that inherits both
  `get_queryset()` and `has_object_permission()` from djust. The route's id
  then selects any row of `model`, so every user who passes the view-level
  checks can edit every record by changing the URL. The default is
  deliberately permissive, like Django's `UpdateView`; this warning makes
  the choice visible.
- **Fix**: Override `get_queryset()` to limit the rows the requesting user
  may edit, or `has_object_permission(self, request, obj)` to authorize each
  object. Either one silences the check.
- **Suppression**: `# noqa: S013` on the `class` line, or
  `DJUST_CONFIG = {'suppress_checks': ['S013']}`.
- **Availability**: `ModelFormMixin` is not in a released version yet.

### S014 — Editable secret field on the serialization floor
- **Severity**: Warning
- **Method**: Class inspection of imported `ModelForm` subclasses (`base_fields`; nothing is
  constructed, mounted or queried). Django's own forms and test modules are skipped.
- **What it detects**: A `ModelForm` whose class has an editable field that is both on the
  serialization floor and SECRET-LIKE: a `password` column, a name with a `password` / `secret` /
  `token` / `key` / `hash` / `salt` / `pwd` / `otp` word (`api_token`, `secret_key`), a
  `sensitive_field_types` column, or a password-widget field. djust draws such a field WITHOUT its stored
  value, and a browser posts an empty control as `""`, so submitting the form unchanged overwrites the
  column. A password-widget field is not reported (Django draws it empty by design, and a person types a
  new value into it). Privilege flags (`is_staff`, `is_superuser`), selects and ordinary declared-sensitive
  text (`email`) keep rendering their real value and are not reported.
- **Fix**: Declare the form field `disabled=True` (Django then ignores what is posted and keeps the stored
  value; a `FormMixin` view that edits an existing row does it for you, so this reports forms a classic
  view uses), leave the field out of `Meta.fields`, or opt the model field out of the floor with
  `djust_serialize_sensitive_fields`. HTML `disabled` / `readonly` and leaving the control out of the page do
  NOT protect the column.
- **Limits**: A field added in `__init__` is not seen (the check reads `base_fields`). A form used only
  from a `FormMixin` view is protected at runtime (`get_form()` sets `disabled=True`) and is still
  reported: the check cannot tell which view uses a class. A `get_form()` / `_create_form()` override that
  does not call `super()` is not protected and is why the class is reported.
- **Suppression**: `# noqa: S014` on the `class` line, or
  `DJUST_CONFIG = {'suppress_checks': ['S014']}`.

### S015 — Computed member reads an excluded field
- **Severity**: Warning
- **Method**: Source inspection of every installed model with a non-empty `djust_exclude_fields`
  (Django's own models are skipped; their inherited methods are read). The source of each explicit
  `get_*` method and `@property` (the members the serializer collects, inherited ones such as
  `AbstractUser.get_full_name` included), and of every other public zero-argument method the
  application's own model classes define (the floor proxy answers `{{ obj.label }}` as a call), is
  parsed; nothing is called or queried.
- **What it detects**: A member that reads an excluded field through `self.<field>`,
  `getattr(self, "<field>")`, or up to three hops of `self.<helper>` / `self.<property>`.
  `djust_exclude_fields` keeps the FIELD out of the serialized row and off the floor proxy, but the
  eager serializer still serializes explicit `get_*` methods and `@property` values, and the floor proxy
  still answers a zero-argument method: a custom `User` excluding `last_name` still renders it through
  `{{ user.get_full_name }}`.
- **Fix**: Add the member to `djust_exclude_fields` too, or list the fields a template may read in
  `djust_serializable_fields` (an allowlist).
- **Limits**: Dynamic access (`getattr(self, name)` with a computed name, a helper on another object)
  is not seen; a member whose source cannot be read (built with `exec`, a C extension) is skipped.
- **Suppression**: `DJUST_CONFIG = {'suppress_checks': ['S015']}`.

<!-- END GENERATED check-sections:S -->

---

## Template Checks (T)

<!-- BEGIN GENERATED check-sections:T: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### T001 — Deprecated @click/@input syntax
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: Old `@click="..."` / `@input="..."` attribute syntax, replaced by `dj-click` / `dj-input`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T001"]`
- **False positives**: Alpine.js uses the same `@click` spelling, so a template that contains `x-data` is skipped. A partial that relies on an `x-data` in another file is still reported. Text inside `{% verbatim %}` is not read

### T002 — dj-view without dj-root
- **Severity**: Info
- **Method**: Template parse, shared with T012 (real attributes; `{% extends %}` parents followed)
- **What it detects**: A template's own markup declares `dj-view`, and no element of the rendered page, parents included, has `dj-root`. A root inside `<body>`, or on `<body>` itself, still connects: djust infers `dj-root` from `dj-view` on the client and the server. A `dj-view` on `<html>` or `<head>` is not reassured: it is T025's warning (#3302), and T002 stays silent for it. The hint suggests writing `<div dj-root>` instead, since djust stamps `dj-view` itself. A child whose `{% extends %}` parent cannot be loaded is skipped, as T012 skips it
- **Not covered (#3225)**: A template with `dj-*` directives and neither `dj-root` nor `dj-view`. Before #3225, T002 fired on that template too and called it "OK", but nothing is inferred there and the page never connects. That case is T012's warning
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T002"]` or `DJUST_CONFIG = {"suppress_checks": ["T002"]}`
- **False positives**: None known

### T003 — wrapper_template uses {% include %}
- **Severity**: Info
- **Method**: Regex (template scan)
- **What it detects**: A `wrapper_template` uses Django `{% include %}` instead of `{% liveview_content %}`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T003"]`
- **False positives**: Base templates that use `{% include %}` for SVG sprites, modals, or other non-LiveView partials — the heuristic can fire incorrectly on these

### T004 — document.addEventListener for djust events (use window)
- **Severity**: Warning
- **Method**: Regex (template/JS scan)
- **What it detects**: `document.addEventListener("djust:..."` for a djust event that is dispatched on `window` (e.g. `djust:push_event`, `djust:before-navigate`, `djust:error`, `djust:shell-swapped`, `djust:vdom-cache-applied`, `djust:upload:*`) — those listeners belong on `window`, not `document`
- **Exempt (#1809)**: The djust events that the client dispatches on `document` are **not** flagged — `djust:navigate-start`, `djust:navigate-end`, `djust:hvr-applied`, `djust:layout-changed`, `djust:ws-reconnected`. Listening for these on `document` is correct.
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T004"]` or `DJUST_CONFIG = {"suppress_checks": ["T004"]}` (the `suppress_checks` form was a no-op before #1809)
- **False positives**: None for the window-dispatched events; the document-dispatched family above is exempt as of #1809

### T005 — dj-view and dj-root on different elements
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: `dj-view` and `dj-root` appear in the same template but on different elements
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T005"]`
- **False positives**: Intentional split layouts (uncommon)

### T010 — dj-click used for navigation
- **Severity**: Warning
- **Method**: Template scan (regex over each tag: `dj-click` plus a navigation-style attribute)
- **What it detects**: an element with `dj-click` and a navigation-style attribute (`data-view`, `data-tab`, `data-page`, `data-section`, or the same names as `dj-value-*`); prefer `dj-patch` for URL state updates. Names are matched whole, so `data-viewport` and `dj-value-viewer` do not count
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T010"]`
- **False positives**: In-view tab or page state that is not URL state, such as djust's own Tabs component (`dj-click="activate_tab" dj-value-tab=...`); suppress it for those templates

### T011 — Unsupported Django template tags
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: Django template tags not yet implemented in the Rust renderer — these are **silently ignored** at render time, producing no output
- **Currently flagged tags**: none — every Django built-in tag is implemented (`{% ifchanged %}` was the last, #2650). The set is derived from the engine's generated support lists (`docs/TEMPLATE_BACKEND.md`) and pinned by test, so this check goes live again only if a future Django tag is not yet implemented
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T011"]` or `{# noqa: T011 #}` in the template
- **False positives**: Base templates processed by Django's Python renderer rather than the Rust renderer
- **Note**: `{% extends %}` and `{% block %}` are **fully supported** by the Rust renderer since template inheritance was implemented; T011 does not flag them

### T012 — Template with dj-* directives but no dj-root or dj-view
- **Severity**: Warning
- **Method**: Template parse (#3225). The template is read with Django's template lexer. Its constant `{% extends %}` parent and `{% include %}`s are loaded with the project's Django engine and flattened by `djust._internal.render.template_bindings`: the parent is followed for the root, and includes count as part of the template. Only real attributes of real elements count, so prose such as `<code>dj-click="save"</code>` or a string in a `<script>` does not. Each parent and include is loaded and parsed once per check run, however many pages share it. Without a Django engine, extends children are skipped and includes are not followed
- **What it detects**: Template uses `dj-*` attributes that need a connected LiveView but has neither a `dj-root` nor a `dj-view` attribute. djust stamps `dj-view` only onto a `dj-root` element, and the client mounts only `[dj-view]`, so such a page renders but never connects: no event fires and nothing updates. Before #3171 only `dj-view` satisfied the check, so a template written the documented way (`<div dj-root>`, with djust stamping `dj-view` server-side) was flagged
- **Which attributes (#3225)**: every server-event directive in the client's directive table (`djust._internal.render.template_bindings.DIRECTIVES`: `dj-click`, `dj-input`, `dj-submit`, `dj-keydown.enter`, `dj-poll`, `dj-mounted`, `dj-viewport-top`/`-bottom`, `dj-paste`, `dj-window-*`/`dj-document-*` and the rest), plus `dj-model`, `dj-upload` and `dj-upload-drop`. Before #3225 the check knew ten event names, so a template driven only by `dj-viewport-bottom`, `dj-model`, `dj-poll` or `dj-upload` got no warning. A test scans the client source and fails when the client reads an attribute the check has not classified, or when a classified one is stale
- **Not flagged**:
  - attributes that work without a connection: `dj-hook` (the client mounts hooks page-wide; only `pushEvent` needs the socket), `dj-update` and `dj-stream-mode`;
  - layout-level attributes that are valid outside a LiveView root (`dj-navigate`, `dj-patch`, `dj-prefetch`, `dj-loading`, `dj-cloak`, `dj-offline-hide`, ...);
  - a child whose root is in the base it `{% extends %}`, or whose parent cannot be loaded (T002 skips it too);
  - a partial another template `{% include %}`s: the includer is checked with it inlined. An include inside `{# #}` or `{% comment %}`, or a template including itself, does not count;
  - the template of a view a `{% live_render "dotted.View" %}` embeds, which renders inside the tag's `dj-view` wrapper. The path must be a string literal that imports when the check runs; `{% live_render view_path %}` with a variable is not followed, so its child template is checked on its own;
  - component templates: an element with a real `dj-component` or `data-component-id` attribute;
  - the template a registered function component names, `@component(template_name="...")` (#4121). The component's module must be imported when the check runs;
  - templates marked `{# djust:partial #}`
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T012"]` or `DJUST_CONFIG = {"suppress_checks": ["T012"]}`
- **False positives**: Partial templates that intentionally omit `dj-root` / `dj-view` because the parent/wrapper template provides it (mark them with `{# djust:partial #}`)

### T013 — dj-view with empty or dynamic value
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: `dj-view=""` (empty) or `dj-view="{{ ... }}"` (Django template variable) — a static dotted-path string is expected
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.T013"]`
- **False positives**: Base templates that use `dj-view="{{ view_path }}"` to inject the view path from context are valid — suppress this check if that pattern is intentional

### T014 — Deprecated data-dj-id attribute
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: Old `data-dj-id` attribute syntax, replaced by `dj-id`
- **Suppression**: Fix the templates; or `SILENCED_SYSTEM_CHECKS = ["djust.T014"]`
- **False positives**: None; the old attribute name is deprecated

### T017 — dj-view / dj-root on a table-section element
- **Severity**: Warning
- **Method**: Regex (template scan)
- **What it detects**: A `dj-view` or `dj-root` attribute placed on an HTML
  table-section element (`<tbody>`, `<thead>`, `<tfoot>`, `<tr>`, `<td>`,
  `<th>`, `<caption>`, `<col>`, `<colgroup>`). Such a view renders to **silent
  garbage**: html5ever foster-parents the table elements out of the tree at
  render time, so `<tbody dj-view="…">{% for %}<tr>…{% endfor %}</tbody>`
  renders as `<html><head></head><body>text</body></html>` (all rows dropped)
  with **no error** (#1837).
- **Fix**: Put `dj-view` / `dj-root` on a wrapping element (the `<table>` or a
  surrounding `<div>`); a table-section element is foster-parented at render
  time and cannot be a standalone parse root.
- **Suppression**: Fix the templates; or
  `DJUST_CONFIG = {"suppress_checks": ["T017"]}`
- **False positives**: None expected; the match is scoped to the same tag
  (`[^>]*?` stops at the table-section tag's own `>`), so a `<div dj-view>`
  wrapping a `<table><tbody>` is never flagged, and a word-boundary on the tag
  name rejects `<trx` / `<tablefoo`. `<table dj-view>` (the recommended wrap
  target) is intentionally not flagged.
- **Scope**: Static check only — it does not change html5ever's HTML5-spec
  foster-parenting; it warns at startup so the silent failure is caught before
  a request hits.

### T018 — Undefined template variable reference (#2824)
- **Severity**: Warning
- **Method**: AST + regex (per-LiveView static analysis, not a per-file scan)
- **What it detects**: A template `{{ variable }}` / `{% if variable %}` /
  `{% for x in variable %}` head reference that resolves to nothing —
  Django (and the Rust engine) render it as an empty string with **no error
  and no warning**, so a typo'd or never-set context name is invisible to
  both the test suite and this check family until now. T018 compares each
  LiveView's template variable references against its statically-derivable
  context: public class attributes, `self.x = ...` assignments anywhere in
  the class (mount, event handlers, mixins), literal `get_context_data()`
  dict-return keys, `{% for %}`-declared loop vars in the same template, and
  the framework/Django-injected names (`csrf_token`, `request`, `user`,
  `messages`, `forloop`, …). Covers both `template_name` (file) and inline
  `template = "..."` views. Delegates its extraction to the same helpers
  `manage.py djust_typecheck` has shipped since v0.5.1 (#849), via a shared
  `_check_view_source()` extraction point. Shared EXTRACTION means the two
  entry points never disagree about what a given template means — but their
  COVERAGE differs by design (#2833): this check additionally covers inline
  `template = "..."` views and additionally skips `{% extends %}` templates
  (below), while `manage.py djust_typecheck` covers `{% extends %}`
  `template_name` templates but not inline ones. Run both for full coverage;
  neither is a superset of the other.
- **Fix**: Set the missing name via `self.x = ...` in `mount()`, return it
  from `get_context_data()`, or fix the typo in the template.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["T018"]}` project-wide,
  or `{# djust_typecheck: noqa name #}` (or bare `{# djust_typecheck: noqa #}`)
  in the template for a single name/template — the same pragma
  `djust_typecheck` already honors, not a second competing convention.
- **False positives avoided**: a dotted attribute tail (`row.options`)
  resolves on the root name only; `{{ value|default:"x" }}` resolves on
  `value` alone; framework-injected names and template-declared loop vars are
  never flagged, nor is a name a tag binds with `as` or `asvar`
  (`{% url "home" as home_url %}`), a translated literal (`{{ _("Yes") }}`),
  or anything inside a comment or `{% verbatim %}`; a view whose `get_context_data()` does anything this check
  can't statically follow (anything beyond a literal dict return or a bare
  `super().get_context_data(...)` delegation) is skipped **entirely**, never
  partially trusted.
- **Known limitation (v1)**: templates using `{% extends %}` are **skipped
  entirely** — a `{% block %}` override's variable references are
  template-inheritance context this check has no way to see (it only reads
  the child template's own source). This trades some false negatives for
  zero false positives on inheritance-based templates, per the issue's own
  guidance that an advisory check with a documented gap is safer than a
  noisy one. The skip is **reported, not silent** (#2833): a run that
  skipped one or more views emits one Info-level `djust.T018` message with
  the skipped count, so `All djust checks passed!` is falsifiable — "passed
  with 2 views skipped" is distinguishable from "examined everything and
  found nothing".
- **Scope**: Static check only; abstract base LiveViews (`abstract = True`)
  are skipped, matching the other V/T checks' convention.

### T019–T022 — Template event bindings (ADR-037)
- **Severity**: Warning (all four, in 1.3)
- **Method**: Each LiveView's and LiveComponent's template is compiled with
  Django's parser, never rendered. `{% extends %}` and constant
  `{% include %}` are followed, every `{% if %}` branch and `{% for %}` body
  is kept, and the result is parsed as HTML. Each literal `dj-*` event binding
  is then checked against its owner. The owner is the view, or the component
  whose template it is. Handlers are resolved through the same discovery
  dispatch uses. Arguments go through the runtime's own parameter policy,
  coercion and strict contract. Nothing is constructed or mounted, no handler
  runs and no queryset is evaluated.
- **What each detects**:
  - `T019`: the name resolves to no browser-callable handler on the owner. This
    covers a missing method, one without `@event_handler` (refused on every
    transport since 2.0, #4101), an output-subscription callback, and a `@push_handler` method. It also
    covers an action or output of a declared interactive component, which a
    view-owned binding never reaches. The last cases are an invalid event name,
    and arguments on a directive that sends its value verbatim (`dj-submit`,
    `dj-keydown`, `dj-keyup`, `dj-click-away`).
  - `T020`: a required argument the binding never sends; an argument the
    handler does not accept; extra positional arguments; or two attributes
    that send the same name. `data-*` attributes are not sent at all (strict
    is the only parameter policy in 2.0): use `dj-value-*`. A
    `data-*` attribute naming a declared parameter is reported whether the
    parameter is required or has a default; with a default the handler would
    otherwise run with it and no error (#4033). A `data-*` attribute that names
    no declared parameter is not reported, even on a `**kwargs` handler, since
    most are unrelated (`data-testid`, `data-bs-toggle`).
  - `T021`: a literal the handler's annotation rejects (`data-count="abc"` for
    `count: int`). Also an unknown wire hint, or one that does not fit the
    declared type (`dj-value-id:bool` for `id: int`), and a field name that is
    not in a static `form_class` for `validate_field` / `submit_form`.
  - `T022`: `data-view-id`, `dj-value-component-id` or similar in markup.
    These are routing context the framework attaches itself, and could
    redirect the event.
- **Not reported** (counted in the coverage report instead):
  - a binding whose name is computed by the template;
  - one inside markup a component or child view owns;
  - one outside the live root;
  - a handler with a `**kwargs` catch-all, whose unknown arguments cannot be
    checked;
  - an attribute set that is itself conditional (missing arguments are then
    unknown).
- **Engine**: a project that lists `DjangoTemplates` is scanned with its
  engine. A project that lists only `DjustTemplateBackend` (the `djust new`
  default) is scanned with a compile-only Django engine built from the same
  directories, installed-app tag libraries, `OPTIONS["libraries"]` and
  builtins. If `TEMPLATES` configures neither, or the engine cannot be built, `T023` (Info) says the checks
  were skipped; silence it with `DJUST_CONFIG = {"suppress_checks": ["T023"]}`.
- **Not seen**: markup rendered by a third-party template tag or a dynamic
  `{% include %}`. Each is recorded as a gap, and the owner's event graph is
  reported as incomplete.
- **Coverage**: `manage.py djust_check` prints a summary line of how many
  bindings were checked, dynamic or unsupported. `djust_check --format json`
  adds a `coverage` object with per-owner counts, per-binding status and gaps.
  Its binding findings carry `owner`, `binding`, `expected` and `supplied`.
- **Suppression**: a local comment with a reason, on the binding's line or the
  line above: `{# noqa: T019 -- rendered by the date-picker widget #}`. A
  noqa without a reason does not suppress these IDs; the message says so.
  `DJUST_CONFIG = {"suppress_checks": ["T019"]}` turns a check off
  project-wide.

### T024 — Floor-excluded user field in a template
- **Severity**: Warning
- **Detects**: `{{ request.user.is_staff }}`, `user.is_superuser`,
  `current_user.password` and the like, in any template a LiveView or
  LiveComponent renders (parents and includes too, and an inline `template`
  string). The serializer never ships `is_staff`, `is_superuser` or
  `password`, so these always render empty or false.
- **Sees**: paths through a variable named `user` or ending `_user`, and a
  `{% with u=request.user %}` / `{% with request.user as u %}` alias of one.
- **Does not see**: a loop variable (`{% for u in users %}`), a user held under
  any other name, or a form field named `password`.
- **Fix**: expose a derived boolean from `mount()` or a context processor; see
  [Staff and superuser checks](website/guides/BEST_PRACTICES.md#staff-and-superuser-checks).
  Suppress one line with `{# noqa: T024 -- <reason> #}`.

### T025 — dj-view / dj-root on `<html>` or `<head>`
- **Severity**: Warning
- **Method**: Regex (template scan; `{% verbatim %}` regions, HTML comments and `<script>` bodies are skipped)
- **What it detects**: A `dj-view` or `dj-root` attribute on the `<html>` or
  `<head>` tag itself. Neither can be a root (the VDOM starts at `<body>`), so
  djust ignores it: the page renders as usual, the client mounts no view, and
  the page stays a plain HTTP page (#3302). `<body>` itself is a supported root,
  so it is not reported.
- **Fix**: Put `dj-root` (or `dj-view`) on `<body>`, or on one element inside it
  that wraps the page content, such as `<div dj-root>` or `<main dj-root>`.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["T025"]}`, or one match
  with `{# noqa: T025 -- <reason> #}` on its line or the line above (the reason
  is required, as for T024)
- **False positives**: The match is scoped to the same tag and reads quoted
  attribute values as units, so `<header>`, `<htmlx>`, `<body-wrapper>`,
  `<html title="dj-root">` and a `>` inside a value or a `{% if a > b %}` are
  handled, and `<html {% if x %}dj-root{% endif %}>` is detected. Text a browser
  never reads as markup is skipped: HTML comments and `<script>` bodies. A
  `<style>` body or a `<textarea>` is not skipped; use the `noqa` comment there.
- **Scope**: Static check only; it does not change how the mount finds the root.

- **Still reported**: A tag inside an HTML comment (`<!-- ... -->`) or a `<script>`
  body. The renderer does not look at HTML context: it renders the component and
  emits the `DeprecationWarning` there too, and in 2.0 it is a template error.
- **False positives**: Rare, and only in exotic templates. A verbatim region is
  found with the regex that A070/A071 use, so a named block closed by a different
  name (`{% verbatim a %}...{% endverbatim b %}`) is read differently from the
  renderer, and a `{% verbatim %}` written inside a `{{ '...' }}` string literal can
  hide a real tag. A tag written inside another tag's attribute value is reported
  once per tag; the renderer warns once.

### T027 — Template name held but not supplied (explicit exposure)
- **Severity**: Warning
- **Method**: AST (the view's source) plus regex (the template), the same
  extraction as T018 and `djust_typecheck`
- **What it detects**: A view under explicit exposure (the default since 2.0)
  whose template reads a name that the view sets as a public attribute
  (`self.count = 0`) or defines as a class value or property, and that
  nothing supplies. Under explicit exposure a template gets the declared
  `state()` fields, what `get_context_data()` returns and what the framework's
  providers supply, so the name renders as empty string with no error. This is
  what a view written for djust 1.x looks like after the default changed. A
  declared field counts as supplied, unless it is `state(render=False)` or the
  view's `get_context_data()` does not build on `super().get_context_data()`.
  T018 does not report it, because T018 counts an attribute as defined.
  The check follows `get_context_data()` through `super()` into djust's own
  classes. Each override supplies the keys of the dict it returns: a returned
  literal, `super().get_context_data(name=...)` keywords, and the keys and
  `name["key"] = ...` writes of a returned local bound to
  `super().get_context_data(...)` or a literal. A local dict that is not
  returned and code in a nested function supply nothing (#4224). Since #4278
  the returned local may also be filled by `name.update(key=...)`,
  `name.update({"key": ...})` and `name.setdefault("key", ...)`, so the
  common `ctx = super().get_context_data(**kwargs); ctx["k"] = ...; return ctx`
  override is checked. A template is read as the runtime reads it: the
  `{% extends %}` chain is resolved and `{% include %}` partials are inlined, so
  a name read only in a base template or an include is reported (without a line
  number, because it is not in the view's own file).
- **Also detects** (#4054): a template name `X_count` that nothing supplies,
  when `X` is supplied (returned from `get_context_data()` or a declared
  field). djust 1.x generated `items_count` from a QuerySet or list `items`;
  explicit exposure does not. The message points at `{{ X|length }}`. The
  check cannot see the value's type, so a supplied string `X` with an
  `X_count` is named too; silence it with the noqa comment below.
- **Fix**: Declare the name with `state()` (it then renders; persisting it or
  sending it to the browser takes `persist=` or `client=True`), or return it
  from `get_context_data()`
  (`return {**super().get_context_data(**kwargs), "total": self.total}`). For
  `X_count`, write `{{ X|length }}`. See
  [Migrating to djust 2.0](website/guides/migrating-to-2.0.md).
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["T027"]}`, or one name
  with a `{# djust_typecheck: noqa name #}` template comment
- **Not checked**: a view on the deprecated 1.x exposure policy (`djust.V028`); a view
  whose `get_context_data()` does something the check cannot follow (it
  passes the context to a helper, calls `ctx.update(other)`, writes
  `ctx[name] = ...` with a non-literal key, or returns something other than
  a literal dict, `super().get_context_data()` or the context local); an inline
  `template` that uses `{% extends %}`. These views are counted in one
  `djust.T027` Info message ("T027: skipped N view(s) ..."), so a clean run
  can be told from one that examined nothing. With `DEBUG = True` the same
  condition is logged at render time for every view, once per view and name,
  on the `djust.exposure` logger (`DJUST_UNSUPPLIED_NAMES = "warn"` logs it
  whatever `DEBUG` is; `"error"` raises `UnsuppliedTemplateNameError` on every
  such render, which fails a test, #4279); at render time the `X_count` notice is given only when `X` is a
  QuerySet, list, tuple or set (the values 1.x counted).

### T029 — Python code emits a `data-*` event argument
- **Severity**: Warning
- **Method**: Source scan (the AST of each application view and component class and of each application template-tag library).
- **What it detects**: a string literal or f-string in a `LiveView`, `LiveComponent` or `Component` class, or in a template-tag module, that builds an element with a `dj-*` event binding and a `data-*` attribute naming an argument of the bound handler. A strict handler never receives `data-*` arguments. Markup assembled by concatenation across literals, built by helper functions outside the scanned classes and libraries, or with dynamic attribute names is not seen.
- **Fix**: emit `dj-value-<name>` instead (`format_html('... dj-value-item-id="{}"', value)`). A `data-*` attribute that only styles or scripts the element can stay.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["T029"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.T029"]`

### T030 — `dj-model` inside a custom block tag body
- **Severity**: Warning
- **Method**: Template scan (each template file's tags, in order).
- **What it detects**: a `dj-model="<field>"` binding in the body of a block tag other than Django's control-flow and structural tags (`if`, `for`, `with`, `block`, `autoescape`, `spaceless`, `partialdef` and the locale/time-zone scope tags; a `{% filter %}` body counts as custom, since its filters rewrite it), including one in a template that a literal `{% include %}` in such a body pulls in (reported at the include). The view's dj-model write allowlist holds only the bindings the last render emitted from template text, and the body of a custom block tag (`{% ifperm %}…{% endifperm %}`, `{% ifchanged %}`, a library block tag) never counts, because the tag decides what of its body reaches the page. A block-tag handler that declares `EMITS_BODY = True` is exempt; the built-in component tags that always emit their body (`card`, `accordion`, `tabs`, `form_group`, `app_shell` and the others listed in `djust.components.rust_handlers.EMITS_BODY_TAGS`) do. `modal`, `dropdown`, `await`, `nav_item`, `{% call %}` / `{% slot %}` and the other tags that can hide their body do not.
- **Fix**: list the field in the view's `allowed_model_fields`, or move the input out of the tag.
- **Suppression**: `DJUST_CONFIG = {"suppress_checks": ["T030"]}` or `SILENCED_SYSTEM_CHECKS = ["djust.T030"]`

### T031 — Invalid browser-local declaration
- **Severity**: Warning
- **Method**: Static scan of LiveView and LiveComponent templates.
- **What it detects**: Invalid literal scope declarations, binding expressions, initial attributes, or local commands. It also detects conflicting owners of a presentation attribute, and an optimistic local command with no later `push` in its chain.
- **Fix**: Follow the hint for the declaration. See [Browser-local state](website/guides/js-commands.md#browser-local-state).
- **Suppression**: `{# noqa: T031 -- <reason> #}` on the declaration line or the line above, or `DJUST_CONFIG = {"suppress_checks": ["T031"]}`.

### T032 — Invalid widget declaration or asset registration
- **Severity**: Warning
- **Method**: Static scan of LiveView and LiveComponent templates and `DJUST_WIDGETS`.
- **What it detects**: Invalid widget registrations, unregistered literal names, missing static assets, duplicate literal IDs, and action mappings to missing or non-callable handlers.
- **Fix**: Follow the hint at the declaration. See [Widgets](website/guides/widgets.md).
- **Suppression**: `{# noqa: T032 -- <reason> #}` on the declaration or preceding line, or `DJUST_CONFIG = {"suppress_checks": ["T032"]}`.

<!-- END GENERATED check-sections:T -->

---

## Code Quality Checks (Q)

<!-- BEGIN GENERATED check-sections:Q: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### Q001 — print() statement found
- **Severity**: Info
- **Method**: AST
- **What it detects**: `print(...)` calls in Python files; use the `logging` module instead
- **Suppression**: `# noqa: Q001` inline or `SILENCED_SYSTEM_CHECKS = ["djust.Q001"]`
- **False positives**: CLI management commands and scripts where `print()` output is intentional

### Q002 — f-string in logger call
- **Severity**: Warning
- **Method**: AST
- **What it detects**: `logger.info(f"...")` — prefer `%`-style formatting or positional args so the string is not evaluated when the log level is disabled
- **Suppression**: `# noqa: Q002` inline or `SILENCED_SYSTEM_CHECKS = ["djust.Q002"]`
- **False positives**: Performance is rarely an issue in practice; this is primarily a style concern

### Q003 — console.log without djustDebug guard
- **Severity**: Info
- **Method**: Regex (JS/template scan)
- **What it detects**: `console.log(...)` not wrapped in a `djustDebug` guard
- **Correct guard**: `if (globalThis.djustDebug) { console.log(...); }`
- **Suppression**: `// noqa: Q003` inline or `SILENCED_SYSTEM_CHECKS = ["djust.Q003"]`
- **False positives**: Intentional debug logging that you intend to remove before merging

### Q004 — Both DropdownMenu classes imported in one module
- **Severity**: Warning
- **Method**: AST (`from ... import DropdownMenu` statements)
- **What it detects**: a module that imports the interactive `DropdownMenu`
  (`djust.components.interactive`, with typed `.on.selected` outputs) and the
  legacy plain `DropdownMenu` renderer (`djust.components.components`). The
  two share a name, so one is easily used where the other was meant.
- **Fix**: import one `DropdownMenu` per module.
- **Suppression**: `# noqa: Q004` on the later import, or `SILENCED_SYSTEM_CHECKS = ["djust.Q004"]`

### Q007 — Overlapping static_assigns and temporary_assigns
- **Severity**: Warning
- **Method**: Runtime (class inspection)
- **What it detects**: A key appears in both `static_assigns` and `temporary_assigns` on the same LiveView
- **Suppression** (any of):
  - Fix the overlap (the real fix; this almost always indicates a logic error)
  - `abstract = True` class attribute on an abstract base
  - `DJUST_CONFIG = {"suppress_checks": ["Q007"]}` — global (fixed in #1607)
  - `SILENCED_SYSTEM_CHECKS = ["djust.Q007"]`
- **False positives**: None; overlapping keys indicate a logic error

### Q010 — Event handler sets nav state without patch()
- **Severity**: Info
- **Method**: AST (low-confidence heuristic)
- **What it detects**: An event handler assigns `self.<name>` where `<name>` looks like navigation state (tab, view, page, step, etc.) without calling `self.patch()` to update the URL
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.Q010"]` or `# noqa: Q010` inline
- **False positives**: Low-confidence heuristic — fires on any handler that sets state variables with navigation-sounding names, even when those variables are not URL parameters

<!-- END GENERATED check-sections:Q -->

---

## Accessibility Checks (Y)

The `Y` category (mnemonic: a11**Y**) scans project template files for
ARIA/WCAG accessibility defects. The regex heuristics are deliberately
conservative so they carry near-zero false positives; the category is
extensible — each check is a single-function-body addition. Templates that show
literal HTML inside `{% verbatim %}` blocks are skipped to avoid false
positives. See the [Accessibility guide](website/guides/accessibility.md) for
the full narrative.

<!-- BEGIN GENERATED check-sections:Y: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### Y001 — interactive element missing an accessible name
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: An interactive `<button>` or `<a href>` whose visible content is icon-only (an HTML entity, `<svg>`, or an `<i>`/`<span>` icon wrapper) and which has no `aria-label`, `aria-labelledby`, or `title` — a screen-reader user hears nothing for such a control
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y001']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y001"]`
- **False positives**: Near zero — inner content containing `{{ variable }}` / `{% tag %}` is conservatively treated as "may resolve to a label" and not flagged; a bare `<a>` without `href` is treated as an anchor target, not a control

### Y002 — `<img>` missing an `alt` attribute
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: An `<img>` tag with no `alt` attribute at all (WCAG 1.1.1, Level A)
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y002']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y002"]`
- **False positives**: Near zero — `alt=""` (the WCAG-correct marker for a decorative image) is not flagged, and an `<img>` whose attributes are injected dynamically (`{% ... %}` / `{{ ... }}`) is treated as "alt may be present" and not flagged

### Y003 — form control missing an associated label
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: An `<input>`, `<select>`, or `<textarea>` form control with no associated label (WCAG 1.3.1 / 3.3.2, Level A). A control is considered labelled if it has a `<label for>` referencing its `id`, a wrapping `<label>`, an `aria-label`, or an `aria-labelledby` — a screen-reader user cannot identify an unlabelled field
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y003']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y003"]`
- **False positives**: Near zero — hidden/submit/button/reset/image `<input>` types are skipped (they need no label); a control whose attributes are injected dynamically (`{% ... %}` / `{{ ... }}`) is treated conservatively as "label may be present" and not flagged; `data-type` attributes are not mistaken for the input `type`

### Y004 — positive `tabindex` value
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: A `tabindex` attribute with a positive value (`tabindex="1"`+), which overrides the natural DOM focus order (WCAG 2.4.3, Level A). `tabindex="0"` (focusable in natural order) and `tabindex="-1"` (focusable only programmatically) are valid and not flagged
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y004']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y004"]`
- **False positives**: Near zero — `tabindex="0"` / `tabindex="-1"` are valid and not flagged; an interpolated value (`tabindex="{{ ... }}"` / `{% ... %}`) is treated conservatively and not flagged; a `data-tabindex` attribute is not mistaken for `tabindex`

### Y005 — `role="img"` element or `<svg>` with no accessible name
- **Severity**: Warning
- **Method**: Tag scan (template file scan)
- **What it detects**: An element with `role="img"`, or an inline `<svg>`, with no non-blank `aria-label` / `aria-labelledby` / `title` attribute and (for an `<svg>`) no non-empty `<title>` child (WCAG 1.1.1, Level A) — a screen reader announces a hand-built chart as just "image"
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y005']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y005"]`
- **False positives**: Low — `aria-hidden="true"`, `role="presentation"`/`"none"` on an `<svg>`, an `<svg>` inside a `<button>` or `<a href>`, a nested `<svg>`, a hidden sprite sheet, an opening tag with `{{ }}`/`{% %}` between its attributes, `<img>` (Y002's), HTML comments and `<script>`/`<style>` bodies are not flagged. So is a graphic inside an element with `aria-hidden="true"` (the wrapper carries the size and colour, the `<svg>` is a plain child); `aria-hidden="false"` on the wrapper hides nothing, and a wrapper with no closing tag is not guessed to cover the rest of the file. A purely decorative icon `<svg>` with no `aria-hidden` on it or on an ancestor, outside a control, is flagged by design: mark it `aria-hidden="true"`

### Y006 — legend item told apart by colour alone
- **Severity**: Warning
- **Method**: Tag scan (template file scan)
- **What it detects**: An `<li>` inside an element whose `class` has a `legend` token (`legend`, `chart-legend`, `legend__list`), with no text, no `{{ }}`/`{% %}`, no `<img alt>`, and no `aria-label` / `aria-labelledby` / `title` on it or inside it (WCAG 1.4.1, Level A)
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['Y006']` or `SILENCED_SYSTEM_CHECKS = ["djust.Y006"]`
- **False positives**: Low — only `<li>` items inside a legend are checked; text, interpolation or a name attribute clears an item; the form `<legend>` element is not a chart legend

<!-- END GENERATED check-sections:Y -->

---

## Vendored Assets Checks (B)

See [Vendoring third-party JS](website/guides/vendored-assets.md), [Scanning a djust app](website/guides/scanning.md) and [ADR-040](adr/040-vendored-assets-and-sboms.md) for the full manifest schema and SBOM setup.

<!-- BEGIN GENERATED check-sections:B: do not edit by hand; edit docs/checks/<ID>.md and run make generated-docs -->

### B001 — manifest unparseable or fails schema
- **Severity**: Error
- **Method**: Runtime (`djust_assets.json` parse, at startup)
- **What it detects**: A manifest, or one asset inside it, doesn't match schema 1 — missing/invalid JSON, wrong `"schema"` value, a file entry missing `"path"`/`"url"` or a valid `"integrity"`, or a `"type"` that can't be inferred. The invalid asset is dropped; its neighbours still load
- **Suppression**: Cannot be suppressed meaningfully — fix the manifest, or `make vendor` if it's a djust-generated one
- **False positives**: None

### B002 — package purl missing `@version` or license
- **Severity**: Error
- **Method**: Runtime (`djust_assets.json` parse, at startup)
- **What it detects**: A `"packages"` entry's `"purl"` has no exact `@version`, or its `"license"` is missing
- **Suppression**: Cannot be suppressed meaningfully — pin the version and add an SPDX license
- **False positives**: None

### B003 — vendored file not found by staticfiles finders
- **Severity**: Error
- **Method**: Runtime (staticfiles finder lookup, at startup)
- **What it detects**: An asset's `"path"` is not found by any configured staticfiles finder
- **Suppression**: Cannot be suppressed meaningfully — fix the path or app configuration
- **False positives**: None

### B004 — vendored file's hash doesn't match its manifest integrity
- **Severity**: Error
- **Method**: Runtime (reads and hashes the file, at startup — about 1 MB total for djust's own bundles, once per `check`/`runserver`/`migrate`, never per request)
- **What it detects**: The file on disk doesn't hash to the manifest's declared `"integrity"` (edited or replaced without regenerating the manifest), or the file couldn't be read
- **Suppression**: Cannot be suppressed meaningfully — `make vendor` (djust) or regenerate the manifest's integrity
- **False positives**: None

### B005 — external asset without `DJUST_ALLOW_EXTERNAL_ASSETS`
- **Severity**: Error
- **Method**: Runtime (settings inspection, at startup)
- **What it detects**: A manifest declares an external (`"url"`) file while `DJUST_ALLOW_EXTERNAL_ASSETS` is `False` (the default)
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.B005"]`, or set `DJUST_ALLOW_EXTERNAL_ASSETS = True` if intentional
- **False positives**: None; vendoring is the default deliberately

### B006 — external asset without integrity
- **Severity**: Error
- **Method**: Runtime (`djust_assets.json` parse, at startup)
- **What it detects**: An external (`"url"`) file has no `"integrity"`
- **Suppression**: Cannot be suppressed meaningfully — add the SRI hash
- **False positives**: None

### B007 — `requires_assets` names an undeclared asset
- **Severity**: Error
- **Method**: Runtime (`Component` subclass scan, at startup)
- **What it detects**: `Component.requires_assets` names an asset no manifest declares
- **Suppression**: Cannot be suppressed meaningfully — declare the asset or install the package that ships it
- **False positives**: None

### B008 — a manifest or SBOM file would be collected as a static file
- **Severity**: Error
- **When**: With `'djust'` above `'django.contrib.staticfiles'` (djust's `collectstatic` is active), only under `check --deploy` and before djust's `collectstatic` collects anything. With any other order, or another app's `collectstatic` override, on every check run, as before #3144
- **Method**: Runtime (staticfiles finder listing — a walk of every static file, which is why it leaves the startup pass when djust's `collectstatic` can run it instead, #3144)
- **What it detects**: A `*.cdx.json`, `*.spdx.json` or `*.bom.json` is found by a staticfiles finder — `collectstatic` would publish it
- **Suppression**: Cannot be suppressed meaningfully — move it outside every static directory
- **False positives**: None

### B009 — a declaration shadows another
- **Severity**: Warning
- **Method**: Runtime (manifest resolution, at startup)
- **What it detects**: Two manifests declare the same asset name; the message names both sources and both versions. Resolution order: project manifests (`DJUST_ASSET_MANIFESTS`, list order) win over apps, and earlier `INSTALLED_APPS` win over later
- **Suppression**: `DJUST_CONFIG['suppress_checks'] = ['B009']` or `SILENCED_SYSTEM_CHECKS = ["djust.B009"]`
- **False positives**: Intentional overrides — for example shipping a security fix for a djust-bundled library ahead of a djust release

### B010 — undeclared external origin in a template
- **Severity**: Warning
- **Method**: Regex (template file scan)
- **What it detects**: A literal `<script src="http…">` or a `<link>` whose `rel` loads a resource (`stylesheet`, `modulepreload`, `preload`, `prefetch`) with `href="http…"` pointing at an origin no manifest declares and `DJUST_ALLOWED_EXTERNAL_ORIGINS` doesn't list; also a malformed `DJUST_ALLOWED_EXTERNAL_ORIGINS` or an entry in it that isn't a bare host (empty host, port, userinfo, path or query)
- **Suppression**: `DJUST_ALLOWED_EXTERNAL_ORIGINS = ["js.stripe.com"]` for an origin that can't be pinned, `{# noqa: B010 #}` on the line, `DJUST_CONFIG['suppress_checks'] = ['B010']`, or `SILENCED_SYSTEM_CHECKS = ["djust.B010"]`
- **False positives**: A heuristic regex scan — an origin assembled at runtime rather than written literally in the template is not seen either way; a tag split across lines is not seen. Links that load nothing (`canonical`, `alternate`, `preconnect`, `dns-prefetch`, `icon`, `manifest`) are ignored

### B011 — `DJUST_SBOM_PATH` not set
- **Severity**: Warning (`--deploy` only)
- **Method**: Runtime (settings inspection)
- **What it detects**: `DJUST_SBOM_PATH` is unset, so `collectstatic` writes no app SBOM
- **Suppression**: `SILENCED_SYSTEM_CHECKS = ["djust.B011"]`, or set `DJUST_SBOM_PATH`
- **False positives**: Apps that don't need a scanner-visible SBOM

### B012 — `DJUST_SBOM_PATH` resolves inside a served directory
- **Severity**: Error
- **Method**: Runtime (settings inspection)
- **What it detects**: `DJUST_SBOM_PATH` is inside `STATIC_ROOT`, `MEDIA_ROOT`, a `STATICFILES_DIRS` entry, or an installed app's `static/` directory, or isn't a `str`/`os.PathLike`. Tagged `staticfiles`, so it also runs among `collectstatic`'s checks
- **Suppression**: Cannot be suppressed meaningfully — move it outside those directories
- **False positives**: None

### B013 — `djust` after `django.contrib.staticfiles`, SBOM won't be written
- **Severity**: Error (`--deploy` only)
- **Method**: Runtime (`INSTALLED_APPS` order inspection)
- **What it detects**: `DJUST_SBOM_PATH` is set, but `'djust'` comes after `'django.contrib.staticfiles'` in `INSTALLED_APPS`, so djust's `collectstatic` override never runs. Fires only when an SBOM path is configured — an app with no `DJUST_SBOM_PATH` sees no new check output regardless of app order
- **Suppression**: Cannot be suppressed meaningfully — move `'djust'` above `'django.contrib.staticfiles'`
- **False positives**: None

### B014 — on-disk SBOM missing or stale
- **Severity**: Error (`--deploy` only)
- **Method**: Runtime (reads the SBOM at `DJUST_SBOM_PATH`, compares its recorded digest against the current registry)
- **What it detects**: The SBOM file is missing, unreadable, or its digest no longer matches the currently declared assets — typically an image built without re-running `collectstatic` after a dependency bump
- **Suppression**: Cannot be suppressed meaningfully — run `collectstatic` (or `manage.py djust_sbom -o PATH`) as part of the build
- **False positives**: None

<!-- END GENERATED check-sections:B -->

---

## Suppression Examples

### Silence a single check globally

```python
# settings.py
SILENCED_SYSTEM_CHECKS = [
    "djust.S005",  # Intentionally public view — no auth required
    "djust.V001",  # Abstract base class, never rendered directly
    "djust.T012",  # Partial templates intentionally omit dj-view
]
```

### Suppress one specific line (Python)

```python
def mount(self, request, **kwargs):
    self.route_map = get_route_map_script()  # noqa: V008  (returns str)
    self.client = MyLightweightClient()      # noqa: V006  (not a service)
```

### Suppress in a Django template

```html
{% load my_custom_tags %}
{# noqa: T011 #}
```

### Suppress in JavaScript

```js
// noqa: Q003
console.log("permanent debug output intentional here");
```

<!-- generated-doc prose-sha256: 4b4e1c9657f6 -->
