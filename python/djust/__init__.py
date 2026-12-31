"""
djust - Blazing fast reactive server-side rendering for Django

This package provides a Phoenix LiveView-style reactive framework for Django,
powered by Rust for maximum performance.

Lazy public names (#2559)
-------------------------
Only the templates-only surface is imported eagerly (``get_template_dirs``,
the Rust extension, ``template_tags`` registration, ``enable_hot_reload``).
Every other name in ``__all__`` -- ``LiveView``, the decorators, the mixins,
``push_to_view`` and friends -- is resolved on first attribute access via
PEP 562 ``__getattr__`` so that ``import djust`` or
``import djust.template.backend`` no longer drags in ``channels`` and the
whole LiveView stack. ``from djust import LiveView`` is unchanged in
behaviour; the object returned is the same one ``djust.live_view.LiveView``
is. Note that ``hasattr(djust, "PresenceMixin")`` therefore IMPORTS
``djust.presence`` (and ``channels``) as a side effect.

Two exported names collide with submodule names: ``live_view`` and
``rate_limit``. ``from djust import live_view`` resolves to the decorator.
``djust.live_view`` is the decorator once ANY lazy name has resolved
(``__getattr__`` re-binds it on every resolution, see
``_rebind_live_view_decorator``), regardless of whether the submodule was
imported first. The one order that differs from the eager pre-#2559 init:
``import djust.live_view`` BEFORE any lazy resolution leaves the attribute
bound to the module until the first resolution.

``djust.rate_limit`` works as the decorator in every order (#3993): before the
submodule is imported it is the decorator; once it is, it is that submodule,
which is callable as the decorator (``djust.rate_limit._RateLimitModule``), so
``import djust.rate_limit as rl`` and ``from djust.rate_limit import X`` keep
giving the module. Import the decorators from ``djust.live_view`` /
``djust.decorators`` directly to sidestep the collision entirely.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import sys
import types
from typing import TYPE_CHECKING

from .utils import get_template_dirs, clear_template_dirs_cache

if TYPE_CHECKING:
    # Static-analysis view of the lazy names: mypy/pyright/IDEs see the real
    # types (PEP 562 alone types every lazy name as ``Any`` and reds the
    # ADR-023 strict-island gate, #1960). Never executed at runtime.
    from .async_result import AsyncResult
    from .live_view import LiveView, live_view
    from .components.base import Component, LiveComponent
    from .components.assigns import Assign, AssignValidationError, Slot
    from .components.function_component import component, clear_components
    from .components.function_component import get_component as get_function_component
    from .decorators import (
        event_handler,
        is_event_handler,
        action,
        is_action,
        server_function,
        is_server_function,
        push_handler,
        is_push_handler,
        permission_required,
        rate_limit,
        state,
        computed,
        debounce,
        throttle,
        on_mount,
        cache,
        background,
    )
    from .auth import LoginRequiredMixin, PermissionRequiredMixin
    from .forms import FormMixin
    from .wizard import WizardMixin
    from .drafts import DraftModeMixin
    from .push import push_to_view, apush_to_view
    from .presence import PresenceMixin, LiveCursorMixin, PresenceManager, CursorTracker
    from .live_tasks import LiveTaskMixin, live_task
    from .routing import live_session, get_route_map_script, DjustMiddlewareStack
    from .streaming import StreamingMixin
    from .uploads import UploadMixin
    from .mixins.flash import FlashMixin
    from .mixins.page_metadata import PageMetadataMixin
    from .mixins.notifications import NotificationMixin
    from .db import notify_on_save, send_pg_notify
    from .markdown import render_markdown as render_markdown

__version__ = "2.0.0rc10"

# The Rust extension is required (2.0): a missing build fails here, loudly.
from ._rust import render_template, diff_html, RustLiveView  # noqa: E402

# Register template tag handlers (url, static, etc.)
# This imports the template_tags module which auto-registers handlers with
# the Rust engine -- a templates-only project needs {% url %} / {% static %}.
try:
    from . import template_tags  # noqa: F401
except ImportError:
    # Template tags module not available (e.g., during initial install)
    pass

# Public name -> (module, attribute). Resolved on first access by ``__getattr__``.
# Every name here MUST also be in ``__all__`` and vice versa (minus the eager
# names); ``tests/test_lazy_package_init_2559.py`` pins both directions and
# that every entry resolves to the source-module object.
_LAZY: dict[str, tuple[str, str]] = {
    "AsyncResult": ("djust.async_result", "AsyncResult"),
    "LiveView": ("djust.live_view", "LiveView"),
    "live_view": ("djust.live_view", "live_view"),
    "Component": ("djust.components.base", "Component"),
    "LiveComponent": ("djust.components.base", "LiveComponent"),
    "Assign": ("djust.components.assigns", "Assign"),
    "AssignValidationError": ("djust.components.assigns", "AssignValidationError"),
    "Slot": ("djust.components.assigns", "Slot"),
    "component": ("djust.components.function_component", "component"),
    "clear_components": ("djust.components.function_component", "clear_components"),
    "get_function_component": ("djust.components.function_component", "get_component"),
    "event_handler": ("djust.decorators", "event_handler"),
    "is_event_handler": ("djust.decorators", "is_event_handler"),
    "action": ("djust.decorators", "action"),
    "is_action": ("djust.decorators", "is_action"),
    "server_function": ("djust.decorators", "server_function"),
    "is_server_function": ("djust.decorators", "is_server_function"),
    "push_handler": ("djust.decorators", "push_handler"),
    "is_push_handler": ("djust.decorators", "is_push_handler"),
    "permission_required": ("djust.decorators", "permission_required"),
    "rate_limit": ("djust.decorators", "rate_limit"),
    "state": ("djust.decorators", "state"),
    "computed": ("djust.decorators", "computed"),
    "debounce": ("djust.decorators", "debounce"),
    "throttle": ("djust.decorators", "throttle"),
    "on_mount": ("djust.decorators", "on_mount"),
    "cache": ("djust.decorators", "cache"),
    "background": ("djust.decorators", "background"),
    "LoginRequiredMixin": ("djust.auth", "LoginRequiredMixin"),
    "PermissionRequiredMixin": ("djust.auth", "PermissionRequiredMixin"),
    "FormMixin": ("djust.forms", "FormMixin"),
    "WizardMixin": ("djust.wizard", "WizardMixin"),
    "DraftModeMixin": ("djust.drafts", "DraftModeMixin"),
    "push_to_view": ("djust.push", "push_to_view"),
    "apush_to_view": ("djust.push", "apush_to_view"),
    "PresenceMixin": ("djust.presence", "PresenceMixin"),
    "LiveCursorMixin": ("djust.presence", "LiveCursorMixin"),
    "PresenceManager": ("djust.presence", "PresenceManager"),
    "CursorTracker": ("djust.presence", "CursorTracker"),
    "LiveTaskMixin": ("djust.live_tasks", "LiveTaskMixin"),
    "live_task": ("djust.live_tasks", "live_task"),
    "live_session": ("djust.routing", "live_session"),
    "get_route_map_script": ("djust.routing", "get_route_map_script"),
    "DjustMiddlewareStack": ("djust.routing", "DjustMiddlewareStack"),
    "StreamingMixin": ("djust.streaming", "StreamingMixin"),
    "UploadMixin": ("djust.uploads", "UploadMixin"),
    "FlashMixin": ("djust.mixins.flash", "FlashMixin"),
    "PageMetadataMixin": ("djust.mixins.page_metadata", "PageMetadataMixin"),
    "NotificationMixin": ("djust.mixins.notifications", "NotificationMixin"),
    "notify_on_save": ("djust.db", "notify_on_save"),
    "send_pg_notify": ("djust.db", "send_pg_notify"),
    "render_markdown": ("djust.markdown", "render_markdown"),
}

# Backwards-compatibility aliases for private modules moved into
# ``djust._internal.{exposure,render,state,transport}/`` (#4530).
# Importing any legacy ``djust._<name>`` resolves to the exact canonical module
# object in ``sys.modules`` (so ``monkeypatch.setattr`` / ``mock.patch`` target
# the same module namespace) without eagerly importing any module at package init.
_INTERNAL_MODULE_ALIASES: dict[str, str] = {
    # exposure
    "djust._exposure": "djust._internal.exposure.core",
    "djust._exposure_auth": "djust._internal.exposure.auth",
    "djust._exposure_child_identity": "djust._internal.exposure.child_identity",
    "djust._exposure_child_persistence": "djust._internal.exposure.child_persistence",
    "djust._exposure_children": "djust._internal.exposure.children",
    "djust._exposure_diagnostics": "djust._internal.exposure.diagnostics",
    "djust._exposure_providers": "djust._internal.exposure.providers",
    "djust._exposure_sessions": "djust._internal.exposure.sessions",
    "djust._exposure_snapshots": "djust._internal.exposure.snapshots",
    "djust._exposure_unsupplied": "djust._internal.exposure.unsupplied",
    # render
    "djust._background_render": "djust._internal.render.background_render",
    "djust._child_rendering": "djust._internal.render.child_rendering",
    "djust._deferred_children": "djust._internal.render.deferred_children",
    "djust._deferred_html": "djust._internal.render.deferred_html",
    "djust._dj_model_bindings": "djust._internal.render.dj_model_bindings",
    "djust._include_guard": "djust._internal.render.include_guard",
    "djust._named_partials": "djust._internal.render.named_partials",
    "djust._page_shell": "djust._internal.render.page_shell",
    "djust._plain_columns": "djust._internal.render.plain_columns",
    "djust._positional_args": "djust._internal.render.positional_args",
    "djust._render_caches": "djust._internal.render.render_caches",
    "djust._render_digest": "djust._internal.render.render_digest",
    "djust._render_frame": "djust._internal.render.render_frame",
    "djust._render_operation": "djust._internal.render.render_operation",
    "djust._render_provenance": "djust._internal.render.render_provenance",
    "djust._shared_render": "djust._internal.render.shared_render",
    "djust._static_render": "djust._internal.render.static_render",
    "djust._template_bindings": "djust._internal.render.template_bindings",
    "djust._template_guards": "djust._internal.render.template_guards",
    "djust._track_static": "djust._internal.render.track_static",
    # state
    "djust._accumulating_containers": "djust._internal.state.accumulating_containers",
    "djust._automatic_state": "djust._internal.state.automatic_state",
    "djust._child_state_index": "djust._internal.state.child_state_index",
    "djust._component_ids": "djust._internal.state.component_ids",
    "djust._component_state": "djust._internal.state.component_state",
    "djust._component_subscriptions": "djust._internal.state.component_subscriptions",
    "djust._held_rows": "djust._internal.state.held_rows",
    "djust._late_save": "djust._internal.state.late_save",
    "djust._lazy_containers": "djust._internal.state.lazy_containers",
    "djust._live_queries": "djust._internal.state.live_queries",
    "djust._per_turn": "djust._internal.state.per_turn",
    "djust._save_policy": "djust._internal.state.save_policy",
    "djust._session_merge": "djust._internal.state.session_merge",
    "djust._snapshot_reuse": "djust._internal.state.snapshot_reuse",
    "djust._state": "djust._internal.state.state",
    "djust._state_flush_request": "djust._internal.state.state_flush_request",
    "djust._state_restore": "djust._internal.state.state_restore",
    "djust._tenant_state": "djust._internal.state.tenant_state",
    # transport
    "djust._async_batch": "djust._internal.transport.async_batch",
    "djust._child_async": "djust._internal.transport.child_async",
    "djust._child_lifecycle": "djust._internal.transport.child_lifecycle",
    "djust._client_chunks": "djust._internal.transport.client_chunks",
    "djust._client_ip": "djust._internal.transport.client_ip",
    "djust._form_data_bounds": "djust._internal.transport.form_data_bounds",
    "djust._http_fallback_baseline": "djust._internal.transport.http_fallback_baseline",
    "djust._idle_sleep": "djust._internal.transport.idle_sleep",
    "djust._live_target": "djust._internal.transport.live_target",
    "djust._outbound_buffer": "djust._internal.transport.outbound_buffer",
    "djust._parameter_contract": "djust._internal.transport.parameter_contract",
    "djust._parameter_metadata": "djust._internal.transport.parameter_metadata",
    "djust._params_form": "djust._internal.transport.params_form",
    "djust._protocol": "djust._internal.transport.protocol",
    "djust._query_budget": "djust._internal.transport.query_budget",
    "djust._server_turn": "djust._internal.transport.server_turn",
    "djust._sse_channels": "djust._internal.transport.sse_channels",
    "djust._sse_navigation": "djust._internal.transport.sse_navigation",
    "djust._sse_slots": "djust._internal.transport.sse_slots",
    "djust._surviving_work": "djust._internal.transport.surviving_work",
    "djust._turn_ports": "djust._internal.transport.turn_ports",
    "djust._view_hooks": "djust._internal.transport.view_hooks",
    "djust._view_lanes": "djust._internal.transport.view_lanes",
    "djust._view_slots": "djust._internal.transport.view_slots",
}


class _LegacyInternalLoader(importlib.abc.Loader):
    def __init__(self, target: str) -> None:
        self._target = target

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> types.ModuleType:
        return importlib.import_module(self._target)

    def exec_module(self, module: types.ModuleType) -> None:
        return None


class _LegacyInternalFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        canonical = _INTERNAL_MODULE_ALIASES.get(fullname)
        if canonical is None:
            return None
        return importlib.machinery.ModuleSpec(fullname, _LegacyInternalLoader(canonical))


if not any(isinstance(f, _LegacyInternalFinder) for f in sys.meta_path):
    sys.meta_path.append(_LegacyInternalFinder())


def __getattr__(name: str):  # PEP 562
    alias_key = f"djust.{name}"
    if alias_key in _INTERNAL_MODULE_ALIASES:
        module = importlib.import_module(alias_key)
        globals()[name] = module
        return module
    try:
        module_name, attr = _LAZY[name]
    except KeyError:
        from ._removed_settings import refuse_removed_name

        refuse_removed_name("djust", name)
        raise AttributeError(f"module 'djust' has no attribute {name!r}") from None
    module = importlib.import_module(module_name)
    value = getattr(module, attr)
    globals()[name] = value
    _rebind_live_view_decorator()
    return value


def _rebind_live_view_decorator() -> None:
    """Pin ``djust.live_view`` to the DECORATOR once the package is in use.

    Importing the ``djust.live_view`` submodule makes the import system bind
    ``djust.live_view`` to the MODULE (that ``setattr`` happens after the
    submodule body runs, so it cannot be intercepted). The eager pre-#2559
    init always re-bound the decorator afterwards; with the lazy init the
    re-bind happens here, on EVERY lazy resolution -- not only when a name
    from ``djust.live_view`` is resolved -- so the binding does not depend on
    WHICH public name was touched first. Contract: after any lazy name has
    resolved, ``djust.live_view`` is the decorator regardless of import
    order; only a submodule-first import with NO lazy resolution yet sees
    the module.
    """
    submodule = sys.modules.get("djust.live_view")
    if submodule is not None and isinstance(globals().get("live_view"), types.ModuleType):
        globals()["live_view"] = submodule.live_view


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))


def enable_hot_reload():
    """
    Enable hot reload in development.

    This function starts a file watcher that monitors .py, .html, .css, and .js files
    for changes. When a change is detected, all connected WebSocket clients are sent
    a reload message, triggering an automatic page refresh.

    Auto-enabled by default (since v0.9.0):
        djust's own ``DjustConfig.ready()`` auto-calls this whenever
        ``DEBUG=True`` and the ``watchdog`` package is installed. You no
        longer need to call it explicitly from your own ``AppConfig.ready()``.
        The function is idempotent — calling it manually is a safe no-op
        when the server is already running, so existing per-consumer calls
        keep working unchanged.

        To opt out (e.g. you orchestrate the file watcher externally), set::

            DJUST_CONFIG = {"hot_reload_auto_enable": False}

    Manual usage (advanced — only needed if auto-enable is disabled):
        # In your Django app's AppConfig.ready() method:
        from djust import enable_hot_reload

        class MyAppConfig(AppConfig):
            def ready(self):
                enable_hot_reload()

        # Or in settings.py (after DJANGO_SETTINGS_MODULE is configured):
        if DEBUG:
            from djust import enable_hot_reload
            enable_hot_reload()

    Configuration (in settings.py):
        DJUST_CONFIG = {
            'hot_reload': True,  # Enable/disable hot reload
            'hot_reload_watch_dirs': None,  # Directories to watch (None = auto-detect BASE_DIR)
            'hot_reload_exclude_dirs': None,  # Additional directories to exclude
        }

    Requirements:
        - DEBUG = True (automatically disabled in production)
        - watchdog package installed (pip install watchdog)
        - Django Channels installed for the reload broadcast (without it the
          watcher still runs but has no socket to notify)

    Notes:
        - Only activates when DEBUG=True
        - Changes are debounced (500ms) to avoid excessive reloads; every
          file saved in the window is handled (``.py`` first), and an
          editor's atomic save (temp file renamed over the original) counts
          as a change to the original
        - Excludes common directories: node_modules, .git, __pycache__, .venv, etc.
        - Hot reload messages are broadcast to all connected LiveView clients
    """
    import logging

    logger = logging.getLogger(__name__)

    try:
        from django.conf import settings
    except ImportError:
        logger.warning("[HotReload] Django not configured, hot reload disabled")
        return

    # Only enable in DEBUG mode
    if not getattr(settings, "DEBUG", False):
        return

    # Check config
    from djust.config import config

    if not config.get("hot_reload", True):
        logger.info("[HotReload] Hot reload disabled in config")
        return

    # Check if watchdog is available
    try:
        from djust.dev_server import hot_reload_server, WATCHDOG_AVAILABLE
    except ImportError:
        logger.warning("[HotReload] dev_server module not available, hot reload disabled")
        return

    if not WATCHDOG_AVAILABLE:
        logger.warning("[HotReload] watchdog not installed. Install with: pip install watchdog")
        return

    # Check if already started
    if hot_reload_server.is_running():
        logger.debug("[HotReload] Hot reload already running")
        return

    # Auto-detect watch directories
    watch_dirs = config.get("hot_reload_watch_dirs")
    if watch_dirs is None:
        watch_dirs = [settings.BASE_DIR]

    exclude_dirs = config.get("hot_reload_exclude_dirs")

    import asyncio
    import importlib.util

    # The reload broadcast rides the LiveView WebSocket, which needs
    # ``channels``. ``djust.websocket`` is imported only when a change has to
    # be broadcast, and only when channels is installed, so a templates-only
    # project running with DEBUG=True keeps the file watcher without pulling
    # the LiveView stack into every process (#2566). Without channels there
    # is no socket to broadcast on, so the change handler is a no-op.
    can_broadcast = importlib.util.find_spec("channels") is not None
    if not can_broadcast:
        logger.info(
            "[HotReload] channels is not installed; file changes are watched but not broadcast"
        )

    # HVR is opt-out via DJUST_CONFIG["hvr_enabled"] (default True).
    # When disabled we fall back to the pre-v0.6.1 behavior (template +
    # full page reload for every file change).
    hvr_enabled = bool(config.get("hvr_enabled", True))

    # Callback to broadcast reload via WebSocket.
    #
    # v0.6.1: .py changes go through the HVR path — reload the module in
    # this process, then broadcast the resulting class-swap metadata so
    # every connected consumer can apply the swap in-place. Non-.py
    # changes (templates, CSS, JS, etc.) take the legacy template-refresh
    # path unchanged.
    def on_file_change(file_path: str):
        """Called when a file changes - broadcasts reload to all clients."""
        if not file_path.lower().endswith(".py"):
            # A template edit keeps the view class, whose cached template hash
            # would otherwise key the saved renderer of the old template.
            try:
                from djust.hot_view_replacement import note_template_change

                note_template_change(file_path)
            except Exception:  # noqa: BLE001 — dev-only safety net
                logger.exception("[HotReload] template hash reset failed")
        if file_path.lower().endswith(".py"):
            # #2602: a templatetags module added (or renamed) while the server
            # runs must be seen by the next ``{% load %}``. The installed-
            # library scan is process-cached; drop it on ANY .py change rather
            # than matching ``templatetags/`` in the path. The drop is a
            # pointer write; the re-scan is paid by the next load.
            try:
                from djust.template_libraries import invalidate_installed_cache

                invalidate_installed_cache()
            except Exception:  # noqa: BLE001 — dev-only safety net
                logger.exception("[HotReload] template-library cache invalidation failed")

        async def _dispatch():
            if not can_broadcast:
                return
            from djust.websocket import LiveViewConsumer

            is_py = hvr_enabled and file_path.lower().endswith(".py")
            if is_py:
                try:
                    from djust.hot_view_replacement import (
                        broadcast_hvr_event,
                        reload_module_if_liveview,
                    )

                    result = reload_module_if_liveview(file_path)
                except Exception:  # noqa: BLE001 — dev-only safety net
                    logger.exception("[HotReload] HVR module reload failed")
                    result = None
                if result is not None:
                    await broadcast_hvr_event(result, file_path)
                    return
            await LiveViewConsumer.broadcast_reload(file_path)

        try:
            # Get or create event loop
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

            # Schedule the broadcast
            if loop.is_running():
                asyncio.create_task(_dispatch())
            else:
                loop.run_until_complete(_dispatch())
        except Exception as e:
            logger.error("[HotReload] Error broadcasting reload: %s", e)

    # Start the hot reload server
    try:
        hot_reload_server.start(
            watch_dirs=watch_dirs, on_change=on_file_change, exclude_dirs=exclude_dirs
        )
        banner = "[HotReload] Hot reload enabled for directories: %s" % ", ".join(
            str(d) for d in watch_dirs
        )
        # Never stdout: ready() runs this for every management command, and
        # ``manage.py <cmd> > file`` would otherwise start with the banner
        # (#3298). Always straight to stderr, never through ``logger``: whether a
        # log record reaches a terminal depends on handlers and levels this code
        # cannot see (``apps.py`` always installs one, so a ``hasHandlers()``
        # guard is vacuous), and routing here printed it nowhere under a
        # non-console handler or a WARNING-level console handler (#3312).
        sys.stderr.write(banner + "\n")
    except Exception as e:
        # logger.error reaches stderr through logging's last-resort handler.
        logger.error("[HotReload] Failed to start hot reload server: %s", e)


__all__ = [
    "LiveView",
    "live_view",
    "AsyncResult",
    "Component",
    "LiveComponent",
    # Declarative assigns & slots
    "Assign",
    "AssignValidationError",
    "Slot",
    # Function components
    "component",
    "clear_components",
    "get_function_component",
    "event_handler",
    "is_event_handler",
    "action",
    "is_action",
    "server_function",
    "is_server_function",
    "push_handler",
    "is_push_handler",
    "permission_required",
    "rate_limit",
    "state",
    "computed",
    "debounce",
    "throttle",
    "render_template",
    "diff_html",
    "RustLiveView",
    "FormMixin",
    "WizardMixin",
    "DraftModeMixin",
    "push_to_view",
    "apush_to_view",
    "enable_hot_reload",
    "get_template_dirs",
    "clear_template_dirs_cache",
    # Presence tracking
    "PresenceMixin",
    "LiveCursorMixin",
    "PresenceManager",
    "CursorTracker",
    "LiveTaskMixin",
    "live_task",
    # Navigation & URL state
    "live_session",
    "get_route_map_script",
    # Middleware
    "DjustMiddlewareStack",
    # Streaming
    "StreamingMixin",
    # File uploads
    "UploadMixin",
    # Flash messages
    "FlashMixin",
    # Page metadata
    "PageMetadataMixin",
    # Authentication & authorization
    "LoginRequiredMixin",
    "PermissionRequiredMixin",
    # on_mount hooks
    "on_mount",
    # Caching / background-work decorators
    "cache",
    "background",
    # Database change notifications (pg_notify bridge)
    "NotificationMixin",
    "notify_on_save",
    "send_pg_notify",
    # Safe server-side Markdown rendering
    "render_markdown",
]
