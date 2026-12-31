"""
Development server utilities for hot reload functionality.

This module provides file watching and hot reload capabilities for djust development.
"""

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileSystemEvent

    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False

    # Stubs so the module is importable without watchdog. Hot reload is a
    # dev-only feature (`djust[dev]` extra); production installs that only
    # need `manage.py check` must be able to import this module — and
    # `djust.checks.check_hot_view_replacement` imports
    # `WATCHDOG_AVAILABLE` from here. Without these stubs, the class
    # definitions below reference undefined names and the whole module
    # fails to load. HotReloadServer.start() already short-circuits on
    # `WATCHDOG_AVAILABLE = False`, so these stubs are never instantiated
    # in a running process; they exist purely to satisfy the class
    # statements at import time.
    class FileSystemEventHandler:  # type: ignore[no-redef]
        pass

    class FileSystemEvent:  # type: ignore[no-redef]
        src_path: str = ""
        is_directory: bool = False

    class Observer:  # type: ignore[no-redef]
        """Stub — real Observer never instantiated without watchdog."""

        pass


logger = logging.getLogger(__name__)


class DjustFileChangeHandler(FileSystemEventHandler):
    """
    Handles file system events and triggers reload callbacks.

    Watches for changes to .py, .html, .css, and .js files and debounces
    rapid changes to avoid excessive reloads.
    """

    WATCHED_EXTENSIONS = {".py", ".html", ".css", ".js"}
    DEBOUNCE_SECONDS = 0.5  # Wait 500ms after last change before reloading

    def __init__(self, on_change_callback: Callable[[str], None]):
        """
        Initialize the file change handler.

        Args:
            on_change_callback: Function to call when files change (receives file path)
        """
        super().__init__()
        self.on_change_callback = on_change_callback
        self._last_change_time: float = 0
        self._pending_reload = False
        # Every distinct path saved in the current debounce window, in order.
        self._pending_paths: Dict[str, None] = {}
        self._debouncing = False
        self._reload_lock = threading.Lock()
        self._debounce_thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()

    def should_reload_for_path(self, path: str) -> bool:
        """Check if file should trigger a reload."""
        # Ignore hidden files, __pycache__, .pyc files
        if "/__pycache__/" in path or path.endswith(".pyc") or "/.git/" in path:
            return False
        # Editor temp files: an atomic save writes ``.!123!views.py`` (BSD
        # sed), ``.#views.py`` (emacs lock), ``views.py~`` and renames over the
        # original; the rename is what reaches on_moved with the real name.
        name = os.path.basename(path)
        if name.startswith(".") or name.endswith("~"):
            return False

        # Check if file has a watched extension
        return Path(path).suffix in self.WATCHED_EXTENSIONS

    def schedule_reload(self, path: str) -> None:
        """Schedule a reload after debounce period.

        Every distinct path saved in the window is reported once the window
        closes (``.py`` files first, so a template refresh renders with the
        reloaded view), not only the first one.
        """
        with self._reload_lock:
            if self._stopped.is_set():
                return
            self._last_change_time = time.time()
            self._pending_reload = True
            self._pending_paths[path] = None

            # A window is already open: it will report this path too. Not
            # ``is_alive()``: the thread outlives its window while it runs the
            # callbacks, and a save made then must open a new window.
            if self._debouncing:
                return
            self._debouncing = True

            # Start new debounce thread
            self._debounce_thread = threading.Thread(
                target=self._debounced_reload, args=(path,), daemon=True
            )
            self._debounce_thread.start()

    def _debounced_reload(self, path: str) -> None:
        """Wait for debounce period then trigger reload for every saved path."""
        while True:
            if self._stopped.wait(self.DEBOUNCE_SECONDS):
                return

            with self._reload_lock:
                # Check if enough time has passed since last change
                if time.time() - self._last_change_time < self.DEBOUNCE_SECONDS:
                    continue
                paths = list(self._pending_paths) if self._pending_reload else []
                self._pending_reload = False
                self._pending_paths = {}
                self._debouncing = False
                break
        paths.sort(key=lambda p: not p.lower().endswith(".py"))
        for changed in paths:
            if self._stopped.is_set():
                return
            logger.info("[HotReload] File changed: %s", changed)
            self.on_change_callback(changed)

    def stop(self, timeout: float = 2) -> None:
        """Report nothing more: drop the pending paths and end the debounce thread.

        Stopping the observer alone left that thread running, so a save made
        just before the stop was still reported after it. Waits up to
        ``timeout`` seconds for a callback that is already running.
        """
        with self._reload_lock:
            self._stopped.set()
            self._pending_reload = False
            self._pending_paths = {}
            thread = self._debounce_thread
        # A callback may stop the server itself: a thread cannot join itself.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def on_modified(self, event: FileSystemEvent) -> None:
        """Handle file modification events."""
        # watchdog types ``src_path`` as ``bytes | str``; normalise to ``str``.
        src_path = os.fsdecode(event.src_path)
        if not event.is_directory and self.should_reload_for_path(src_path):
            self.schedule_reload(src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        """Handle a rename: an editor's atomic save lands here, under the real name."""
        # watchdog types ``dest_path`` as ``bytes | str``; normalise to ``str``.
        dest_path = os.fsdecode(getattr(event, "dest_path", "") or "")
        if dest_path and not event.is_directory and self.should_reload_for_path(dest_path):
            self.schedule_reload(dest_path)

    def on_created(self, event: FileSystemEvent) -> None:
        """Handle file creation events."""
        # watchdog types ``src_path`` as ``bytes | str``; normalise to ``str``.
        src_path = os.fsdecode(event.src_path)
        if not event.is_directory and self.should_reload_for_path(src_path):
            self.schedule_reload(src_path)


class HotReloadServer:
    """
    Hot reload server that watches for file changes and broadcasts reload messages.

    Usage:
        # In your Django app startup (apps.py or settings.py):
        from djust.dev_server import hot_reload_server

        if settings.DEBUG and settings.DJUST_CONFIG.get('hot_reload', True):
            hot_reload_server.start(
                watch_dirs=[settings.BASE_DIR],
                on_change=broadcast_reload_to_clients
            )
    """

    def __init__(self) -> None:
        """Initialize the hot reload server."""
        # ``watchdog.observers.Observer`` is a runtime factory alias, not a
        # static class, so it can't be used as a type annotation; ``Any``.
        self.observer: Optional[Any] = None
        self._event_handler: Optional[DjustFileChangeHandler] = None
        self.watch_dirs: Set[Path] = set()
        self.on_change_callback: Optional[Callable[[str], None]] = None
        self._started = False

    def start(
        self,
        watch_dirs: list,
        on_change: Callable[[str], None],
        exclude_dirs: Optional[Set[str]] = None,
    ) -> None:
        """
        Start watching for file changes.

        Args:
            watch_dirs: List of directory paths to watch
            on_change: Callback function to call when files change
            exclude_dirs: Set of directory names to exclude (e.g., {'node_modules', '.git'})
        """
        if not WATCHDOG_AVAILABLE:
            logger.warning("[HotReload] watchdog not installed. Install with: pip install watchdog")
            return

        if self._started:
            logger.warning("[HotReload] Server already started")
            return

        self.on_change_callback = on_change
        self.observer = Observer()

        # Store exclude dirs for potential future handler extension
        # Currently the handler has built-in exclusions
        if exclude_dirs is None:
            exclude_dirs = {
                "node_modules",
                ".git",
                "__pycache__",
                ".venv",
                "venv",
                "staticfiles",
                "media",
                ".pytest_cache",
                ".mypy_cache",
            }
        self.exclude_dirs = exclude_dirs

        # Set up file change handler
        event_handler = DjustFileChangeHandler(on_change_callback=on_change)
        self._event_handler = event_handler

        # Schedule observers for each watch directory
        for watch_dir in watch_dirs:
            watch_path = Path(watch_dir).resolve()

            if not watch_path.exists():
                logger.warning("[HotReload] Watch directory does not exist: %s", watch_path)
                continue

            self.watch_dirs.add(watch_path)
            self.observer.schedule(event_handler, str(watch_path), recursive=True)
            logger.info("[HotReload] Watching: %s", watch_path)

        # Start the observer
        self.observer.start()
        self._started = True
        logger.info("[HotReload] Hot reload server started")

    def stop(self) -> None:
        """Stop watching for file changes and drop the ones not reported yet."""
        if self.observer and self._started:
            self.observer.stop()
            self.observer.join(timeout=2)
            if self._event_handler is not None:
                self._event_handler.stop()
                self._event_handler = None
            self._started = False
            logger.info("[HotReload] Hot reload server stopped")

    def is_running(self) -> bool:
        """Check if the hot reload server is running."""
        return self._started and self.observer is not None


# Global singleton instance
hot_reload_server = HotReloadServer()
