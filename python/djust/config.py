"""
Configuration system for djust

Provides centralized configuration for:
- CSS framework (Bootstrap 5, Tailwind CSS, None)
- Field rendering options
- Component defaults
- Template preferences
- Serialization behavior (strict mode, depth limits)
"""

import copy
import logging
import os
import threading
from collections.abc import Mapping
from typing import Any, ClassVar, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

#: Django's ``DATA_UPLOAD_MAX_NUMBER_FIELDS`` / ``DATA_UPLOAD_MAX_MEMORY_SIZE`` defaults, the defaults of
#: ``max_form_fields`` / ``max_form_data_size`` (#3834). Defined here, not in ``_form_data_bounds``,
#: because the config loads at ``django.setup()`` and that module must not.
DEFAULT_MAX_FORM_FIELDS = 1000
DEFAULT_MAX_FORM_DATA_SIZE = 2_621_440
#: ``max_form_members`` (#3844): how many keys, values and nested containers a form's data may hold.
#: 100x Django's field limit; at the per-member cost of an event (~0.7 us in the state sync, measured
#: in #3844) it keeps an event at the cap to ~70 ms where the size limit alone allowed ~1.8 s.
DEFAULT_MAX_FORM_MEMBERS = 100_000
#: ``max_outbound_buffer_bytes`` (#3658): 4 MiB of frames waiting for one slow client.
DEFAULT_MAX_OUTBOUND_BUFFER_BYTES = 4 * 1024 * 1024
#: The three form-data limits (#3834, #3844). Every one is a non-negative integer (``0`` = no limit),
#: validated when the config loads AND when a value is written in code (``set`` / ``update``, #3858).
_FORM_LIMIT_KEYS = ("max_form_fields", "max_form_data_size", "max_form_members")
#: Non-negative integer limits validated like the form limits (``0`` = no limit).
_INT_LIMIT_KEYS = _FORM_LIMIT_KEYS + ("max_outbound_buffer_bytes",)

#: The project-wide default of ``LiveView.http_status_of_state`` (#3706): a mapping of a state name to
#: the HTTP status the page answers for it. Validated like the form limits, on load and on every
#: ``set`` / ``update`` that names it; a bad value is the default (no map, the page answers 200).
_STATUS_MAP_KEY = "http_status_of_state"
#: Every key whose written value is sanitized, so what a reload replays is what is stored (#3858).
#: On/off switches whose value must be a real ``bool`` (train/2.0-ai review N1): ``bool("false")``
#: is ``True``, so a kill-switch read from an environment variable would silently stay on.
_BOOL_SWITCH_KEYS = ("state_models_as_handles", "log_exception_detail")
_FALSE_SPELLINGS = frozenset({"false", "0", "no", "off"})
_TRUE_SPELLINGS = frozenset({"true", "1", "yes", "on"})
_SANITIZED_KEYS = _INT_LIMIT_KEYS + (_STATUS_MAP_KEY,) + _BOOL_SWITCH_KEYS


def valid_http_status_map(value: Any) -> bool:
    """Whether *value* is a usable ``http_status_of_state``: a mapping of state names (``str``) to HTTP
    status codes (``int``, not ``bool``, 100-599). Empty is valid and means "no map"."""
    if not isinstance(value, Mapping):
        return False
    return all(
        isinstance(state, str)
        and isinstance(status, int)
        and 100 <= status <= 599  # also refuses True / False (== 1 / 0)
        for state, status in value.items()
    )


#: Flat ``DJUST_*`` settings aliasing keys of the ``service_worker`` dict.
_SERVICE_WORKER_ALIASES = (("DJUST_STATE_SNAPSHOT_ENABLED", "state_snapshot_enabled", bool),)


def _detached(value: Any) -> Any:
    """``value`` with every dict, list and set in it copied, leaves shared (#3218).

    What ``get()``/``as_dict()`` hand out and what ``set()``/``update()`` store:
    an in-place edit of a returned container must not reach the live config,
    where it would be unrecorded and silently undone by the next reload, and a
    caller keeping the container it passed in must not edit the config through
    it. Leaves are shared rather than deep-copied, so a config value that is an
    arbitrary object (a class, a callable) is returned as itself.
    """
    if isinstance(value, dict):
        return {k: _detached(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_detached(v) for v in value]
    if isinstance(value, set):
        return set(value)
    return value


def _set_path(target: Dict[str, Any], key: str, value: Any) -> None:
    """``target[a][b] = value`` for ``key == "a.b"``, creating dicts as needed."""
    keys = key.split(".")
    for k in keys[:-1]:
        if not isinstance(target.get(k), dict):
            target[k] = {}
        target = target[k]
    target[keys[-1]] = value


def _overlapping(contrib: Dict[str, Any], key: str) -> Dict[str, Any]:
    """The entries of a settings contribution that touch config path ``key``."""
    return {
        path: value
        for path, value in contrib.items()
        if path == key or key.startswith(path + ".") or path.startswith(key + ".")
    }


class LiveViewConfig:
    """
    Central configuration for djust framework behavior.

    Usage:
        # In settings.py
        LIVEVIEW_CONFIG = {
            'css_framework': 'bootstrap5',
            'field_class': 'form-control',
            'error_class': 'invalid-feedback',
        }

        # Or programmatically
        from djust.config import config
        config.set('css_framework', 'tailwind')
    """

    # Default configuration
    _defaults: ClassVar[Dict[str, Any]] = {
        # Rate limiting for WebSocket events (token bucket)
        "rate_limit": {
            "rate": 100,
            "burst": 20,
            "max_warnings": 3,
            "max_connections_per_ip": 10,
            "reconnect_cooldown": 5,
            # Dedicated higher-ceiling bucket for binary upload frames (#F17).
            # Legitimate uploads are high-volume (a 10 MB file is ~157 64 KB
            # chunks); this is sized to let a full single-file upload land as a
            # burst, while a sustained flood still depletes the bucket and trips
            # the abuse-disconnect.
            "upload_rate": 200,
            "upload_burst": 400,
        },
        # Pinned session worker pool for WebSocket sync work (#3074). None
        # (default) = asgiref's one shared thread for every session; True /
        # "auto" = one thread per available CPU (max 32); an int = that many
        # threads. Each session stays on one thread. See djust.worker_pool.
        "worker_threads": None,
        # A context manager factory ``wrapper(view, step, turn)`` (or its
        # dotted path) entered on the thread around each sync step djust runs
        # for a view: handler, mount, handle_params, start_async callback,
        # get_context_data. None (default) = no wrapper. See djust.sync_turn.
        "sync_turn_wrapper": None,
        # Run-time measurement of ``LiveView.query_budget`` (#3701): None
        # (default) = log a warning for a phase over its budget while DEBUG is
        # on or under pytest, nothing otherwise; "warn" / "error" = measure
        # regardless of DEBUG and log / raise QueryBudgetExceeded; "off" =
        # never. A view that declares no query_budget is never measured. See
        # djust._query_budget.
        "query_budget": None,
        # Time every turn and split it into phases (handler, render, diff,
        # send, ...): OpenTelemetry spans and histograms when
        # opentelemetry-api is installed (``djust[otel]``), a Server-Timing
        # header on HTTP answers under DEBUG or DJUST_EXPOSE_TIMING, and the
        # split in the turn_timings endpoint. See djust.observability.tracing.
        "tracing": False,
        # The HTTP status a page answers for a state it renders itself, for every view that does
        # not declare ``http_status_of_state`` itself (#3706): ``{"not_found": 404, "gone": 410}``.
        # A view's own attribute wins, then this; ``{}`` = no project-wide map.
        "http_status_of_state": {},
        # With worker_threads on: True (default) pins each WebSocket session to
        # one pool thread; False gives it a lane, its calls one at a time and
        # in order on any free thread of the pool, so a slow hop of one session
        # no longer holds up the sessions sharing its thread. See
        # djust.worker_pool._Lane.
        "worker_pinning": True,
        # Seconds without a render after which an open page's rendered tree is packed and its
        # render caches are dropped, to save memory (0 = never). The next render unpacks it and
        # renders the whole template once. See djust._idle_sleep.
        "sleep_idle_pages_after": 60,
        # Maximum incoming WebSocket message size in bytes (0 = no limit)
        "max_message_size": 65536,  # 64KB
        # How much a client may put into one form's submitted data over the socket (#3834): the
        # field count and the characters of keys + values, defaulting to Django's
        # DATA_UPLOAD_MAX_NUMBER_FIELDS (1000) and DATA_UPLOAD_MAX_MEMORY_SIZE (2.5 MB). A frame is
        # bounded by max_message_size; a form's data is the sum of many frames. 0 = no limit.
        "max_form_fields": DEFAULT_MAX_FORM_FIELDS,
        "max_form_data_size": DEFAULT_MAX_FORM_DATA_SIZE,
        # How many members (keys, values, nested containers) a form's data may hold. The size limit
        # bounds characters, not the time an event takes: millions of tiny members fit in 2.5 MB and
        # each is walked on every event (#3844). 0 = no limit.
        "max_form_members": DEFAULT_MAX_FORM_MEMBERS,
        # How many views one WebSocket may host besides the page view: the
        # ``dj-lazy`` and ``mount_batch`` views, each a view of its own (#3252).
        "max_views_per_connection": 64,
        # Seconds an explicit view's socket reuses the session (and user) it
        # last read from the store for its events' authorization (#4399). Each
        # event reread it before: one session SELECT per event on the default
        # backend. A logout, flush or expiry elsewhere therefore stops a live
        # socket within this window, not on its very next event. 0 = reread on
        # every event.
        "session_recheck_interval": 5,
        # Bytes of outbound frames one connection may have waiting while the
        # client reads slowly (#3658). Past it a WebSocket is closed with 1013
        # and an SSE stream is ended, and the client reconnects and resyncs.
        # The frame next in line is not counted, so one large frame is always sent. 0 = no limit.
        "max_outbound_buffer_bytes": DEFAULT_MAX_OUTBOUND_BUFFER_BYTES,
        # ``event_security`` was removed in 2.0 (#4101): only @event_handler
        # methods are client events, on every transport. "open" / "warn" fail
        # startup (``djust._removed_settings``); "strict" is accepted and ignored.
        # LiveView transport mode
        "use_websocket": True,  # Set to False to use HTTP polling instead of WebSocket
        # Which client bundle the LiveView injects (#4007). "core" (default):
        # client-core.js, which loads the optional chunks (uploads, virtual
        # list, cursor overlay, tutorial bubble, service worker) only when the
        # page uses them (at load or when a patch renders them). "full":
        # client.js, every module up front, nothing loaded later.
        "client_bundle": "core",
        # WebSocket per-message compression advisory flag (v0.6.0).
        # permessage-deflate negotiation actually happens in the ASGI
        # server — Uvicorn/Daphne both support it by default. This flag
        # is the declarative "we want compression" signal that
        # djust_audit / debug-panel introspection surface, and that
        # application code can branch on (e.g. to skip a manual
        # JSON.stringify optimization that only helps without the
        # wire-level compress). Costs ~64 KB of zlib context per open
        # connection — disable on extreme-connection-density
        # deployments (100k+/worker).
        "websocket_compression": True,
        # Debug settings
        "debug_vdom": False,  # Enable detailed VDOM patching debug logs
        # DEBUG-only browser debug panel (debug-panel.js/.css, its toolbar
        # button and the per-event ``_debug`` payload). Set False to keep the
        # rest of the DEBUG tooling (client-dev.js hot reload, error overlay)
        # without the panel. Read through ``debug_panel_enabled()``.
        "debug_panel": True,
        "debug_panel_max_history": 50,  # Maximum number of events/patches to keep in debug panel history
        "debug_auto_open_on_error": False,  # Auto-open debug panel on first error/warning (DEBUG mode only)
        # Colocated JS hook namespacing (Phoenix 1.1 parity).
        # "lax"    - bare hook name, no prefix (default, compat)
        # "strict" - prefix with <view-module>.<view-qualname> so two views
        #            can both define `Chart` without colliding.
        # Per-tag opt-out: {% colocated_hook "X" global %} always emits bare name.
        # This is also readable from settings.DJUST_CONFIG["hook_namespacing"]
        # via the template tag (kept here for discoverability / system-check tooling).
        "hook_namespacing": "lax",
        # Automatic SPA navigation (#1734, ADR-021). When True,
        # {% djust_client_config %} emits a <meta name="djust-auto-navigate">
        # flag (and auto-emits the route map, #1733) and the client installs ONE
        # delegated click listener that SPA-navigates plain <a href> links whose
        # path resolves in the (auth-filtered, #1758) route map — Turbo-Drive-
        # style, no djust attributes needed.
        #
        # Default ON as of v1.1 (ADR-021 Stage 3): native dj-navigate is djust's
        # canonical SPA-navigation model, so it is the zero-config default. It
        # degrades gracefully — links whose path does NOT resolve in the route
        # map (external, non-LiveView, etc.) full-reload exactly as before, and
        # the opt-out matrix still applies (modifier/middle-click, target/
        # download, hash-only, data-no-navigate). Opt OUT with
        # ``LIVEVIEW_CONFIG["auto_navigate"] = False`` (e.g. apps that wire their
        # own external TurboNav). On 1.0.x this defaulted OFF (opt-in).
        "auto_navigate": True,
        # Output for a strict Content-Security-Policy (#3979, #4146): a
        # ``style-src`` and ``script-src`` without 'unsafe-inline'.
        # OFF (default): components write what they always have, an inline
        # ``style`` for a checked width, colour or height (there at first paint,
        # and with JavaScript off) and an inline ``onclick`` on NavBar's menu
        # toggle and the theme alert's and toast's close button (no script
        # needed). ON (``LIVEVIEW_CONFIG["csp_strict"] = True``): free-form
        # values are ``data-dj-style-*`` attributes the client applies through
        # the CSSOM (the page head carries ``<meta name="djust-styles"
        # content="attrs">``), and those handlers are markers that static
        # modules handle from a delegated listener.
        "csp_strict": False,
        # The same switch under the name it shipped with (#3979): either on means
        # strict (``components.utils.csp_strict``). Setting both to different
        # values is reported by the system check ``djust.C039``.
        "csp_strict_styles": False,
        # Hot Reload (Development)
        "hot_reload": True,  # Enable hot reload in development (requires DEBUG=True)
        "hot_reload_watch_dirs": None,  # Directories to watch (None = auto-detect BASE_DIR)
        "hot_reload_exclude_dirs": None,  # Directories to exclude (None = use defaults)
        # Auto-call enable_hot_reload() from DjustConfig.ready() in DEBUG.
        # Set to False if you orchestrate the file watcher externally (e.g.
        # watchfiles wrapping uvicorn) and want full manual control.
        "hot_reload_auto_enable": True,
        # Tag libraries (``{% load %}`` names) whose tags never mount a child
        # view with ``{% live_render %}``. A live mount of an explicit
        # ``template_name`` page skips the full page-shell render when no
        # template of the page can mount one (#4295); a ``{% load %}`` of any
        # other library that registers tags keeps that render (#4298). A library
        # can also vouch for itself with ``register.djust_childless = True``
        # (#4302); inclusion-tag templates are not scanned either way.
        "childless_tag_libraries": [],
        # Once-a-day notice of newer releases / security advisories on the
        # dev server and in ``manage.py check``. Cached, silent on failure,
        # never runs with DEBUG=False. See docs/website/guides/update-check.md.
        "update_check": True,
        # Hot View Replacement (v0.6.1) — state-preserving Python code
        # reload in dev. Gated on DEBUG=True AND hot_reload=True.
        "hvr_enabled": True,
        # Field names the debug panel's State tab removes from both states
        # before it encodes a bug capture with its Share button (#4184), e.g.
        # ``LIVEVIEW_CONFIG['bug_capture_default_scrub'] = ["password"]``.
        "bug_capture_default_scrub": [],
        # JIT Serialization (Phase 5)
        "jit_serialization": True,  # False skips JIT auto-serialization (#2984)
        "jit_debug": False,  # Debug logging for JIT serialization
        # jit_cache_backend / jit_cache_dir / jit_redis_url and
        # debug_components / component_wrapper_class / component_loading_class
        # were removed in 1.3 (#2984): nothing read them.
        "serialization_max_depth": 3,  # Max depth for nested model serialization (e.g., lease.tenant.user = 3 levels)
        # Rows read through a related manager's ``.all`` (``{% for g in
        # u.groups.all %}``, ``{{ u.groups.all|length }}``). The relation is an
        # unevaluated QuerySet, and the serializer read all of it with no
        # bound (#3788). At most this many rows are read per ``.all`` -- a SQL
        # LIMIT on an unevaluated QuerySet -- the rest are dropped and a
        # warning is logged. The default is a ceiling no ordinary page reaches
        # (a template rendering 100,000 related rows is already past usable);
        # lower it to bound memory, ``0`` removes it. A cap is not
        # free of cost to correctness: ``{{ u.groups.all|length }}`` reports
        # the capped count, so a template that needs a total should read
        # ``.count`` (never capped, one query), and one that needs one row
        # ``.first`` / ``.exists``.
        "queryset_all_row_cap": 100_000,
        # A to-many relation the template reads only through a method
        # (``.all.count``, ``.all.first.name``, ``.count``, ``.exists``), by index
        # (``.all.0.name``) or for its length (``.all|length``, ``{% if %}``)
        # needs at most a row of it, yet the JIT prefetched the WHOLE relation for
        # every parent row (#4326). This is the most queries that may replace that
        # one prefetch query: when the QuerySet is sliced and (parent rows) x
        # (distinct light reads of the relation: ``count``, ``exists``,
        # ``all.1`` ... each one query per row) is at most this, the relation is
        # not prefetched and each parent row runs its own ``COUNT`` / ``LIMIT``.
        # Otherwise (unsliced, more parents or reads) the prefetch stays. The
        # default ``1`` never adds a query: it replaces one query with one; raise
        # it to trade a few queries for not loading large relations, ``0`` always
        # prefetches.
        "queryset_light_relation_max_parents": 1,
        # Serialization behavior (issue #292)
        # When False (default): non-serializable values are converted via str() fallback with a warning log
        # When True: non-serializable values raise TypeError with actionable error message
        # Always emits warning logs before fallback, even in non-strict mode
        "strict_serialization": False,  # Raise TypeError for non-serializable values instead of str() fallback
        # Per-item loop render cache (#1967/#1969/#1970). When True, the Rust
        # renderer caches each loop item's rendered fragment (and parsed VNode
        # subtree) by a content hash and reuses them across render_with_diff()
        # calls, turning a pure reorder of a large keyed list from O(n)
        # re-renders into O(changed). Default ON since #2062 (graduated after
        # soaking flag-OFF from v1.1.0rc5, with byte-identity ON==OFF proven
        # across the template matrix and the #2067 cross-loop keyspace fix
        # landed first). Set False to opt OUT (kill-switch). Only applies to
        # position-INDEPENDENT loop bodies that read nothing but the loop
        # variable; bodies using {% if %}/{% cycle %}/nested loops/forloop or
        # outer-context reads are auto-excluded (correct by construction).
        # A view whose loop items change on almost every render turns the
        # cache off for itself, for the rest of that view instance's lifetime,
        # after a streak of low-hit renders (#3071; see
        # RustBridgeMixin._LOOP_CACHE_BYPASS_AFTER).
        "loop_render_cache_enabled": True,
        # #3936 / #3949 (ADR-027 addendum): hand the renderer a floored model
        # HANDLE for each state key holding a model (a Model, a QuerySet, a
        # list of models), bound for the render only. A filtered rebinding
        # (``{% with q=user|default:user %}{{ q.groups.count }}``), a custom
        # filter or tag and ``pprint`` then see the model as the Django backend
        # does, not its serialized dict. State, change detection and the wire
        # keep the dict. A key the flag-off path already answers (QuerySet
        # methods, JIT-walked rows) keeps that path. Default ON since 2.0
        # (#3936 / #3949, maintainer decision 2026-11-22). ``False`` is the
        # kill-switch: every state model renders from its serialized dict again
        # (a filtered rebinding of one then renders empty on an explicit view,
        # and a custom filter or tag is handed a ``dict``).
        "state_models_as_handles": True,
        # Keep exception text and tracebacks of an explicit view's failures in
        # production server logs and fire Django's ``got_request_exception``
        # (error trackers such as Sentry) on every transport (#4180). Server log
        # and error-tracker sinks only: client frames and HTTP responses stay
        # generic either way. Off by default.
        "log_exception_detail": False,
        # Seconds one page-POST fallback request waits, in total, for the
        # ``start_async`` / ``@background`` work it runs before answering
        # (#3634). ``None`` (default) = no deadline: a task that does not return
        # holds the POST open for as long as it runs, and a sync callback runs
        # on the request thread. A positive number runs each task on a worker
        # thread the request does not join; when the budget is spent the
        # fallback stops waiting, cancels an ``async def`` callback, hands
        # ``handle_async_result`` a ``TimeoutError`` and answers. A sync
        # callback cannot be cancelled: it keeps running, abandoned. Anything
        # that is not a number from above 0 up to ``threading.TIMEOUT_MAX`` means
        # no deadline (system check ``djust.C028``). Does not touch the socket or SSE transports.
        "http_fallback_background_timeout": None,
        # #4108: the page-POST fallback answers an event with patches when it
        # can show that the browser displays the render it diffs against (the
        # client echoes a keyed digest of that render). It costs a second
        # render per event; the answer is the difference instead of the whole
        # page, and the page's client state (unsent input, opened <details>,
        # client-set classes) is left alone. ``False`` keeps the whole-page
        # answer for every view; a view opts out alone with
        # ``http_fallback_patches = False``.
        "http_fallback_patches": True,
        # #4108: gzip a page-POST answer of 200 bytes or more for a client that
        # accepts it, with Django's ``GZipMiddleware`` rules, whatever the
        # project's middleware or proxy does for ``application/json``. ``False``
        # leaves compression to the deployment.
        "http_fallback_compress": True,
        # `virtual_keyed_ops`, `django_value_repr` and `template_auto_call`
        # were kill switches that defaulted ON; 2.0 hard-wired all three and
        # removed the keys (see `djust._removed_settings`).
        # #1987: TYPE-based serialization floor (defense-in-depth over the
        # name/method floor). A list of Django field CLASS names (matched
        # anywhere in a field's MRO) to always exclude from client-bound
        # serialization — e.g. ["BinaryField", "MyEncryptedField"]. BinaryField
        # and best-effort encrypted-field types are excluded unconditionally;
        # this adds project-specific types. FileField/ImageField are never
        # excluded (they serialize a URL).
        "sensitive_field_types": [],
        # CSS Framework
        "css_framework": "bootstrap5",  # Options: 'bootstrap4', 'bootstrap5', 'tailwind', None
        # Theme classes for the form adapters (as_live / as_live_field), by slot:
        # {"input": "...", "label": "...", "radio_group": "...", ...}. A slot set
        # here wins over the framework section below; "" means no class. The slots
        # are djust.frameworks.FORM_CLASS_SLOTS.
        "form_classes": {},
        # Bootstrap 4 classes (NYC Core Framework, gov sites, legacy projects)
        "bootstrap4": {
            "field_class": "form-control",
            "field_class_invalid": "form-control is-invalid",
            "select_class": "custom-select",
            "error_class": "invalid-feedback",
            "error_class_block": "invalid-feedback d-block",
            "help_text_class": "form-text text-muted",
            "label_class": "",
            "checkbox_class": "custom-control-input",
            "checkbox_label_class": "custom-control-label",
            "checkbox_wrapper_class": "custom-control custom-checkbox",
            "radio_class": "custom-control-input",
            "radio_label_class": "custom-control-label",
            "radio_wrapper_class": "custom-control custom-radio",
            "legend_class": "col-form-label pt-0",
            "invalid_class": "is-invalid",
            "field_wrapper_class": "form-group",
            "button_primary_class": "btn btn-primary",
            "button_secondary_class": "btn btn-secondary",
        },
        # Bootstrap 5 classes
        "bootstrap5": {
            "field_class": "form-control",
            "field_class_invalid": "form-control is-invalid",
            "select_class": "form-select",
            "error_class": "invalid-feedback",
            "error_class_block": "invalid-feedback d-block",
            "help_text_class": "form-text",
            "label_class": "form-label",
            "checkbox_class": "form-check-input",
            "checkbox_label_class": "form-check-label",
            "checkbox_wrapper_class": "form-check",
            "radio_class": "form-check-input",
            "radio_label_class": "form-check-label",
            "radio_wrapper_class": "form-check",
            "legend_class": "col-form-label pt-0",
            "invalid_class": "is-invalid",
            "field_wrapper_class": "mb-3",
            "button_primary_class": "btn btn-primary",
            "button_secondary_class": "btn btn-secondary",
        },
        # Tailwind CSS classes
        "tailwind": {
            "field_class": "block w-full rounded-md border-gray-300 shadow-sm focus:border-indigo-500 focus:ring-indigo-500 sm:text-sm",
            "field_class_invalid": "block w-full rounded-md border-red-300 pr-10 text-red-900 placeholder-red-300 focus:border-red-500 focus:outline-none focus:ring-red-500 sm:text-sm",
            "error_class": "mt-2 text-sm text-red-600",
            "error_class_block": "mt-2 text-sm text-red-600",
            "label_class": "block text-sm font-medium text-gray-700",
            "checkbox_class": "h-4 w-4 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500",
            "checkbox_label_class": "ml-2 block text-sm text-gray-900",
            "checkbox_wrapper_class": "flex items-center",
            "field_wrapper_class": "mb-4",
            "button_primary_class": "inline-flex justify-center rounded-md border border-transparent bg-indigo-600 py-2 px-4 text-sm font-medium text-white shadow-sm hover:bg-indigo-700 focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:ring-offset-2",
            "button_secondary_class": "inline-flex justify-center rounded-md border border-gray-300 bg-white py-2 px-4 text-sm font-medium text-gray-700 shadow-sm hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:ring-offset-2",
        },
        # Plain HTML (no framework)
        "plain": {
            "field_class": "",
            "field_class_invalid": "error",
            "error_class": "error-message",
            "error_class_block": "error-message",
            "label_class": "",
            "checkbox_class": "",
            "checkbox_label_class": "",
            "checkbox_wrapper_class": "",
            "field_wrapper_class": "",
            "button_primary_class": "button primary",
            "button_secondary_class": "button secondary",
        },
        # Field rendering options
        "render_labels": True,
        "render_help_text": True,
        "render_errors": True,
        "auto_validate_on_change": True,
        # Service worker (v0.5.0 P3) — opt-in instant shell + reconnection bridge.
        # These values are informational for tooling / system checks; the
        # actual runtime knobs live in the client-side registration call
        # (``djust.registerServiceWorker({...})``) and in the SW itself.
        "service_worker": {
            "main_selector": "main",  # element whose innerHTML is the "main" swap target
            "shell_cache_name": "djust-shell-v1",  # Cache API bucket key for the cached shell
            "reconnect_buffer_cap": 50,  # max buffered WS messages per connection id
            # VDOM patch cache (v0.6.0) — per-URL HTML snapshots served
            # instantly on popstate, then reconciled against the live
            # WebSocket mount reply.
            "vdom_cache_enabled": True,
            "vdom_cache_ttl_seconds": 1800,  # 30 minutes
            "vdom_cache_max_entries": 50,
            # Signed client snapshot of ``state(persist="client")`` fields.
            # Mirrors ``DJUST_STATE_SNAPSHOT_ENABLED``, its master switch.
            "state_snapshot_enabled": True,
        },
        # @loading attribute configuration (Phase 5)
        "loading_grouping_classes": [
            "d-flex",  # Bootstrap flex container
            "btn-group",  # Bootstrap button group
            "input-group",  # Bootstrap input group
            "form-group",  # Bootstrap form group
            "btn-toolbar",  # Bootstrap button toolbar
        ],
    }

    def __init__(self) -> None:
        self._config: Dict[str, Any] = copy.deepcopy(self._defaults)
        # Serializes every write to ``_config`` / ``_programmatic`` against a
        # reload (#3218): a reload on another thread between ``set()``'s write
        # and its record used to rebuild without the value.
        self._lock = threading.RLock()
        # Values written in code (``set`` / ``update``), in write order, each
        # with the settings contribution in force when it was written (#3217).
        # A reload from settings replays them, so reloading on
        # ``override_settings`` never drops a project's ``AppConfig.ready()``
        # configuration.
        self._programmatic: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
        # What the settings contributed at the last load: ``{path: value}``.
        self._contrib: Dict[str, Any] = {}
        # Whether this object, not the environment, set ``DJUST_VDOM_TRACE``.
        self._vdom_trace_set = False
        # #2164/#2166: Django settings can be UNREADABLE at the moment this
        # module is imported — a project whose ``asgi.py`` imports djust before
        # it sets ``DJANGO_SETTINGS_MODULE`` gets ``ImproperlyConfigured`` from
        # the ``getattr`` below, which the broad ``except`` then swallows. The
        # singleton would keep pure defaults FOREVER, silently, so every
        # ``LIVEVIEW_CONFIG`` key a reader consults is wrong in that process.
        # Record whether the load actually happened so ``ready()`` can recover.
        self._settings_loaded = False
        self._load_from_settings()

    def _load_from_settings(self) -> None:
        """Load configuration from Django settings, in place, if available."""
        with self._lock:
            # Copy-on-write (#3218 review): readers iterate ``_config``
            # without the lock, so it is never mutated in place.
            new = _detached(self._config)
            loaded, contrib = self._apply_settings(new)
            if loaded:
                self._settings_loaded = True
                self._contrib = contrib
            self._validate_config(new)
            self._config = new
            self._sync_vdom_trace(new)

    def _apply_settings(self, target: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        """Apply the Django settings the config reads onto ``target``.

        Returns whether the settings could be read, and what they contributed
        as ``{path: value}`` (dotted paths for the nested aliases).
        """
        contrib: Dict[str, Any] = {}
        try:
            from django.conf import settings

            live_cfg = getattr(settings, "LIVEVIEW_CONFIG", None) or {}
            if live_cfg:
                # Copied: the aliases below write into nested dicts, which
                # must not be the settings module's own objects (#3218).
                target.update(_detached(live_cfg))
                contrib.update(live_cfg)
            # #1993: also honor LiveView runtime keys set in the similarly-named
            # ``DJUST_CONFIG`` dict as a fallback. The two dicts are defined in
            # the same module and easy to confuse — ``DJUST_CONFIG`` already
            # backs tenancy/presence/state-backend/suppress_checks — so a
            # ``max_message_size`` / ``rate_limit`` set
            # there was a SILENT no-op (this method only read ``LIVEVIEW_CONFIG``).
            # Adopt only keys that are genuine LiveView config keys (present in
            # the defaults) so unrelated tenancy/presence keys aren't pulled in;
            # ``LIVEVIEW_CONFIG`` WINS on a collision (it is the documented home),
            # and each adopted key logs a debug breadcrumb naming where it came
            # from, surfacing the ambiguity rather than resolving it silently.
            djust_cfg = getattr(settings, "DJUST_CONFIG", None)
            if isinstance(djust_cfg, dict):
                for key, value in djust_cfg.items():
                    if key in self._defaults and key not in live_cfg:
                        target[key] = _detached(value)
                        contrib[key] = value
                        logger.debug(
                            "djust: applied LiveView config key %r from "
                            "DJUST_CONFIG (its documented home is LIVEVIEW_CONFIG)",
                            key,
                        )
            # ``DJUST_STATE_SNAPSHOT_ENABLED``, a top-level alias for the
            # ``service_worker`` dict's ``state_snapshot_enabled``. The other
            # flat ``DJUST_*`` aliases were removed in 2.0
            # (``djust._removed_settings``).
            sw_cfg = target.setdefault("service_worker", {})
            for setting_name, key, cast in _SERVICE_WORKER_ALIASES:
                if hasattr(settings, setting_name):
                    sw_cfg[key] = cast(getattr(settings, setting_name))
                    contrib["service_worker." + key] = sw_cfg[key]
            # Reached only if every settings read above succeeded.
            return True, contrib
        except ImportError:
            # Django not installed
            pass
        except Exception:
            # Settings not configured yet (e.g., ImproperlyConfigured during import)
            # We catch Exception here because the ImproperlyConfigured import might
            # itself fail if Django is partially installed
            pass
        return False, contrib

    def _sync_vdom_trace(self, target: Dict[str, Any]) -> None:
        """Bridge ``debug_vdom`` to Rust VDOM tracing, so developers only need
        one setting. Undo it only if this object set it (#3217): a reload that
        turns ``debug_vdom`` off must not leave tracing on, and must not clear
        a ``DJUST_VDOM_TRACE`` the environment set itself."""
        if target.get("debug_vdom", False):
            if "DJUST_VDOM_TRACE" not in os.environ:
                os.environ["DJUST_VDOM_TRACE"] = "1"
                self._vdom_trace_set = True
        elif self._vdom_trace_set:
            os.environ.pop("DJUST_VDOM_TRACE", None)
            self._vdom_trace_set = False

    def _rebuild_from_settings(self, keep_programmatic: bool) -> None:
        """Rebuild the whole config and swap it in with one assignment (#3217).

        Readers on other threads (the free-threaded build, a live-server
        thread) see the old dict or the new one, never defaults partway
        through a reload. Values written in code are replayed on top, unless
        the settings now contribute a different value for that path than when
        the value was written: an ``override_settings`` that sets a key wins
        inside the override, and the code-set value returns when it exits.
        """
        with self._lock:
            new: Dict[str, Any] = copy.deepcopy(self._defaults)
            loaded, contrib = self._apply_settings(new)
            self._validate_config(new)
            if keep_programmatic:
                for key, (value, contrib_at_write) in self._programmatic.items():
                    now = _overlapping(contrib, key)
                    if now and now != _overlapping(contrib_at_write, key):
                        continue  # the settings in force set this path themselves
                    _set_path(new, key, copy.deepcopy(value))
            else:
                self._programmatic = {}
            self._config = new
            self._settings_loaded = loaded
            if loaded:
                self._contrib = contrib
            self._sync_vdom_trace(new)

    def _record_programmatic(self, key: str, value: Any) -> None:
        # Latest write last; a write to ``a`` supersedes earlier ``a.b`` writes.
        for existing in [k for k in self._programmatic if k == key or k.startswith(key + ".")]:
            del self._programmatic[existing]
        self._programmatic[key] = (copy.deepcopy(value), dict(self._contrib))

    def _validate_form_limits(self, target: Dict[str, Any]) -> None:
        """Replace each form-data limit in *target* that is not a non-negative integer by its default.

        Run when the config loads and again on every ``set`` / ``update`` that names one (#3858): a
        ``'abc'`` written in code made every form event raise ``TypeError``, ``-5`` refused everything,
        and ``3.7`` / ``True`` were accepted as limits. A bad value is the default, never "no limit"."""
        for key in _INT_LIMIT_KEYS:
            val = target.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                logger.warning(
                    "Invalid %s=%r (must be an integer >= 0; 0 = no limit). Using default %s.",
                    key,
                    val,
                    self._defaults[key],
                )
                target[key] = self._defaults[key]

    def _validate_bool_switches(self, target: Dict[str, Any]) -> None:
        """Make each on/off switch in *target* a real ``bool`` (review N1).

        A string or ``0`` / ``1`` spelling of a boolean (``"false"``, ``"0"``, ``"off"``, from an
        environment-driven settings file) is read as that boolean, with a warning; anything else is
        the default, with a warning. ``bool(value)`` would turn ``"false"`` into ``True``."""
        for key in _BOOL_SWITCH_KEYS:
            if key not in target:
                continue
            val = target[key]
            if isinstance(val, bool):
                continue
            text = str(val).strip().lower() if isinstance(val, (str, int)) else None
            if text in _FALSE_SPELLINGS or text in _TRUE_SPELLINGS:
                parsed = text in _TRUE_SPELLINGS
                logger.warning(
                    "%s=%r is not a bool; read as %s. Set True or False.", key, val, parsed
                )
            else:
                parsed = self._defaults[key]
                logger.warning(
                    "Invalid %s=%r (must be True or False). Using default %s.", key, val, parsed
                )
            target[key] = parsed

    def _validate_status_map(self, target: Dict[str, Any]) -> None:
        """Replace ``http_status_of_state`` in *target* by the default (no map) when it is not a mapping
        of state names to HTTP statuses (#3706). Run where the form limits are, so a value written in
        code is sanitized before it is stored and recorded."""
        val = target.get(_STATUS_MAP_KEY)
        if not valid_http_status_map(val):
            logger.warning(
                "Invalid %s=%r (must be a mapping of state name to HTTP status, 100-599, e.g. "
                "{'not_found': 404}). Using the default: no project-wide map, pages answer 200.",
                _STATUS_MAP_KEY,
                val,
            )
            target[_STATUS_MAP_KEY] = {}

    def _validate_config(self, target: Optional[Dict[str, Any]] = None) -> None:
        """Validate security-critical config values (the live config when
        ``target`` is omitted)."""
        if target is None:
            target = self._config
        # A limit that is not a non-negative integer is the default, never "no limit" (#3834).
        self._validate_form_limits(target)
        self._validate_status_map(target)
        self._validate_bool_switches(target)

        # Validate rate_limit values
        defaults = self._defaults["rate_limit"]
        rl = target.get("rate_limit", {})
        if isinstance(rl, dict):
            for key in (
                "rate",
                "burst",
                "max_warnings",
                "max_connections_per_ip",
                "reconnect_cooldown",
                "upload_rate",
                "upload_burst",
            ):
                val = rl.get(key)
                if val is not None and (not isinstance(val, (int, float)) or val <= 0):
                    logger.warning(
                        "Invalid rate_limit.%s=%r (must be > 0). Using default %s.",
                        key,
                        val,
                        defaults[key],
                    )
                    rl[key] = defaults[key]

        # Warn about risky non-DEBUG settings
        try:
            from django.conf import settings as django_settings

            debug = getattr(django_settings, "DEBUG", True)
        except Exception:
            debug = True

        if not debug:
            if target.get("max_message_size") == 0:
                logger.warning(
                    "max_message_size is 0 (no limit) with DEBUG=False. "
                    "Consider setting a message size limit in production."
                )
            unlimited = [key for key in _FORM_LIMIT_KEYS if target.get(key) == 0]
            if unlimited:
                logger.warning(
                    "%s is 0 (no limit) with DEBUG=False. "
                    "A client can grow a form's data without bound across events.",
                    ", ".join(unlimited),
                )

    def peek(self, key: str) -> Any:
        """The LIVE value of a top-level *key* (no dot notation), or ``None``: not a copy.

        For a reader on a per-row path that only looks at the value. :meth:`get`
        detaches what it returns (#3218), which is the right default and too much
        for a question asked once per attribute of every rendered row. Never edit
        or keep what this returns; use :meth:`get` for that.
        """
        return self._config.get(key)

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value.

        Args:
            key: Configuration key (supports dot notation for nested values)
            default: Default value if key not found

        Returns:
            Configuration value or default. A dict, list or set value is a
            copy: editing it in place does not change the configuration
            (#3218). Use :meth:`set` or :meth:`update` to change a value.

        Example:
            config.get('css_framework')  # 'bootstrap5'
            config.get('bootstrap5.field_class')  # 'form-control'
        """
        # Support dot notation for nested keys
        keys = key.split(".")
        value: Any = self._config

        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
                if value is None:
                    return default
            else:
                return default

        return _detached(value) if value is not None else default

    def set(self, key: str, value: Any) -> None:
        """
        Set a configuration value.

        Args:
            key: Configuration key (supports dot notation for nested values)
            value: Value to set

        Example:
            config.set('css_framework', 'tailwind')
            config.set('bootstrap5.field_class', 'custom-control')

        The write and its record happen under one lock, so a reload on
        another thread cannot fall between them and drop the value (#3218).
        The write is copy-on-write: a new dict is built and swapped in, so a
        lock-free reader copying the old one never sees it change size.
        """
        with self._lock:
            new = _detached(self._config)
            _set_path(new, key, _detached(value))
            if key in _SANITIZED_KEYS:
                # The default replaces a bad value, and that is what is recorded, so a reload replays
                # the sanitized value and not the one written (#3858, #3706).
                self._validate_form_limits(new)
                self._validate_status_map(new)
                self._validate_bool_switches(new)
                value = new[key]
            self._record_programmatic(key, value)
            self._config = new

    def get_framework_class(self, class_type: str) -> str:
        """
        Get a CSS class for the current framework.

        Args:
            class_type: Type of class (e.g., 'field_class', 'error_class')

        Returns:
            CSS class string for the current framework

        Example:
            config.get_framework_class('field_class')  # 'form-control' (Bootstrap)
        """
        framework = self.get("css_framework", "bootstrap5")

        # Handle None or missing framework
        if framework is None:
            framework = "plain"

        result = self.get(f"{framework}.{class_type}", "")
        return str(result) if result is not None else ""

    def ensure_settings_loaded(self) -> bool:
        """Re-read Django settings if the import-time load could not (#2164/#2166).

        Called once from :meth:`djust.apps.DjustConfig.ready`, which Django runs
        strictly after settings are resolved. Returns ``True`` only when a
        recovery load actually happened.

        Deliberately NOT :meth:`reset` — ``reset()`` restores ``_defaults``
        first, which would discard any programmatic ``config.update(...)`` made
        between import and ``ready()`` (another app's ``AppConfig.ready()``
        ordered before djust's, for instance). This is a no-op whenever the
        import-time load succeeded, so the healthy path cannot be clobbered:
        the only process that re-reads is one that got nothing the first time.
        """
        if self._settings_loaded:
            return False
        self._load_from_settings()
        if self._settings_loaded:
            logger.warning(
                "djust: Django settings were unreadable when djust.config was "
                "imported, so LIVEVIEW_CONFIG was ignored; recovered at app "
                "startup. This happens when asgi.py/wsgi.py imports djust "
                "BEFORE setting DJANGO_SETTINGS_MODULE — move the "
                "os.environ.setdefault('DJANGO_SETTINGS_MODULE', ...) above "
                "the djust imports to close the window."
            )
        return self._settings_loaded

    def reset(self) -> None:
        """Reset configuration to defaults plus settings, discarding values
        written in code."""
        self._rebuild_from_settings(keep_programmatic=False)

    def reload_from_settings(self) -> None:
        """Re-read the settings, keeping values written in code (#3217)."""
        self._rebuild_from_settings(keep_programmatic=True)

    def update(self, config_dict: Dict[str, Any]) -> None:
        """
        Update multiple configuration values at once.

        Args:
            config_dict: Dictionary of configuration values

        Example:
            config.update({
                'css_framework': 'tailwind',
                'render_labels': False,
            })
        """
        with self._lock:
            new = _detached(self._config)  # copy-on-write, as in ``set()``
            new.update(_detached(config_dict))
            self._validate_form_limits(new)  # the same rule ``set()`` applies (#3858)
            self._validate_status_map(new)
            self._validate_bool_switches(new)
            for key, value in config_dict.items():
                self._record_programmatic(key, new[key] if key in _SANITIZED_KEYS else value)
            self._config = new

    def as_dict(self) -> Dict[str, Any]:
        """Get the entire configuration as a dictionary: a copy, nested dicts
        included, so editing it does not change the configuration (#3218)."""
        detached: Dict[str, Any] = _detached(self._config)
        return detached


# Global configuration instance
config = LiveViewConfig()

#: Every Django setting the config is built from. A change to any of them
#: reloads the config. Pinned against every settings read in this module,
#: helpers included (#3218), by ``test_config_follows_override_settings_3217``,
#: which lists the reads that deliberately do not reload (``DEBUG``).
_CONFIG_SETTINGS = frozenset(
    {"LIVEVIEW_CONFIG", "DJUST_CONFIG"}
    | {setting_name for setting_name, _, _ in _SERVICE_WORKER_ALIASES}
)


def _reload_on_setting_change(*, setting: str, **kwargs: Any) -> None:
    """Follow ``override_settings`` for the settings the config reads (#3217).

    The singleton reads ``LIVEVIEW_CONFIG`` once and caches it. An
    ``override_settings(LIVEVIEW_CONFIG=...)`` therefore did not take effect
    until something called ``config.reset()``. Worse, a reset done inside the
    override outlived it: ``reauth_on_event=True`` leaked into every later
    test on the worker. ``setting_changed`` fires on both entry and exit, so
    reloading here keeps the cache equal to the settings in force, the way
    djust's other setting-derived caches already do.
    """
    if setting in _CONFIG_SETTINGS:
        config.reload_from_settings()


try:
    from django.core.signals import setting_changed

    setting_changed.connect(_reload_on_setting_change, dispatch_uid="djust.config")
except ImportError:  # pragma: no cover - Django is a hard dependency
    logger.debug("[djust] django unavailable; config will not follow override_settings")


def get_config() -> LiveViewConfig:
    """Get the global configuration instance"""
    return config


def get_djust_config() -> Dict[str, Any]:
    """
    Get the DJUST_CONFIG dictionary from Django settings.

    This provides centralized access to the ``DJUST_CONFIG`` dict used by
    state backends, presence backends, tenants, PWA, and other subsystems.
    Falls back to an empty dict when Django settings are unavailable.

    Returns:
        Dictionary of DJUST_CONFIG settings
    """
    try:
        from django.conf import settings

        result: Dict[str, Any] = getattr(settings, "DJUST_CONFIG", {})
        return result
    except Exception:
        return {}


def valid_http_fallback_background_timeout(value: Any) -> bool:
    """Whether ``value`` is a usable ``http_fallback_background_timeout``.

    A number of seconds greater than 0 and at most ``threading.TIMEOUT_MAX``
    (about 9.2e9, nearly three centuries: the longest a thread can wait, so a
    larger value could never be waited on and is rejected, not clamped). A bool
    is not a number here (``True`` would read as one second). Total: any value,
    however odd (a huge int, ``nan``, a container), answers ``False`` instead of
    raising.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        # An int is compared exactly (no float conversion, so 10**400 is fine);
        # ``nan`` fails both comparisons.
        return bool(0 < value <= threading.TIMEOUT_MAX)
    except (OverflowError, TypeError, ValueError):  # pragma: no cover - defensive
        return False


def http_fallback_background_timeout() -> Optional[float]:
    """The deadline, in seconds, for background work on the page-POST fallback.

    The single reader of ``LIVEVIEW_CONFIG['http_fallback_background_timeout']``
    (also read from ``DJUST_CONFIG``). ``None`` means no deadline, which is also
    what any value that is not a number from above 0 up to
    ``threading.TIMEOUT_MAX`` means; system check ``djust.C028`` reports such a
    value. A config read that raises means no deadline.
    """
    try:
        value = get_config().get("http_fallback_background_timeout")
        return float(value) if valid_http_fallback_background_timeout(value) else None
    except Exception:  # pragma: no cover - defensive
        logger.debug("[djust] http_fallback_background_timeout read failed; no deadline")
        return None


def debug_panel_enabled() -> bool:
    """Whether the browser debug panel is served on this request's pages.

    The single reader of ``LIVEVIEW_CONFIG['debug_panel']`` (also read from
    ``DJUST_CONFIG``). The panel needs ``settings.DEBUG``; with DEBUG on, only
    ``False`` turns it off, so the default keeps the panel. Every panel entry
    point consults this: the ``debug-panel.js`` / ``debug-panel.css`` /
    ``window.DJUST_DEBUG_INFO`` injection (``mixins/post_processing.py``), the
    per-event ``_debug`` payload on WebSocket (``websocket.py``) and HTTP
    (``mixins/request.py``) responses, and the service-worker precache list
    (``management/commands/generate_sw.py``). A config read that raises keeps
    the default.
    """
    try:
        from django.conf import settings

        if not getattr(settings, "DEBUG", False):
            return False
    except Exception:  # pragma: no cover - defensive
        return False
    try:
        return get_config().get("debug_panel", True) is not False
    except Exception:  # pragma: no cover - defensive
        logger.debug("[djust] debug_panel read failed; keeping the default")
        return True
