#!/usr/bin/env python3
"""
djust CLI - Command-line tools for djust developers

Usage:
    python -m djust new <name> [options]  Create a new djust project (recommended)
    python -m djust new <name> --template <minimal-wsgi|saas|ai-chat|crud-generic>
    python -m djust startapp <name>       Create a new djust app

    djust doctor [--prod] [--json]        Audit environment & production readiness
    python -m djust ai <subcommand>       Discover capabilities and UI components

    python -m djust mcp install            Write .mcp.json for Claude Code / Cursor

    djust deploy <slug>                    Deploy current directory to djustlive.com
    djust deploy login                     Log in to djustlive.com

    python -m djust.cli stats             Show state backend statistics
    python -m djust.cli health            Run health checks on backends
    python -m djust.cli profile           Show profiling statistics
    python -m djust.cli analyze <path>    Analyze LiveView templates
    python -m djust.cli clear             Clear state backend caches

    djust serve <module:app> --loops N     Serve with uvicorn on N event loops (3.14t)

    djust replay <blob>                    Open a bug capture in the browser
    djust replay --inspect <blob>          Print the decoded capture as JSON
    djust replay --diff <blob>             Diff state_before against state_after

Examples:
    python -m djust new myapp
    python -m djust new myapp --with-auth --with-db
    python -m djust new myapp --from-schema schema.json
    python -m djust startapp dashboard
    python -m djust.cli stats
"""

import argparse
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def setup_django() -> bool:
    """Set up Django environment if not already configured."""
    try:
        import django
        from django.conf import settings

        if not settings.configured:
            raise django.core.exceptions.ImproperlyConfigured
        return True
    except Exception:
        print("Warning: Django not configured. Some features may be limited.")
        return False


def _saved_state_sessions() -> Optional[list]:
    """The stored sessions holding saved view state, or ``None`` when the
    session engine cannot list its sessions (only ``db`` / ``cached_db`` can)."""
    from importlib import import_module

    from django.conf import settings

    from djust._internal.state.automatic_state import database_sessions_with_saved_state
    from djust._internal.exposure.sessions import CachedDBSession, DBSession

    store = getattr(import_module(settings.SESSION_ENGINE), "SessionStore", None)
    if store is None or not issubclass(store, (DBSession, CachedDBSession)):
        return None
    return list(database_sessions_with_saved_state())


def _print_unlistable_sessions() -> None:
    from django.conf import settings

    print(
        "SESSION_ENGINE %s cannot list its sessions, so saved view state is not shown "
        "here; it expires with each session and after DJUST_SERVER_STATE_MAX_AGE."
        % settings.SESSION_ENGINE
    )


def _exit_on_store_call_failure(error: Exception) -> None:
    """A state-store call failed, in the store or in the ``sync_turn_wrapper``
    it runs inside: say which wrapper, what the CLI passes it, and stop with a
    non-zero exit. Nothing was removed from the session being worked on."""
    from djust.config import config
    from djust.state_store import configured_store, store_tag

    store = configured_store()
    wrapper = config.get("sync_turn_wrapper")
    print("\nError: a call into the state store failed: %s" % error)
    if store is not None:
        print("  Store: %s" % store_tag(store))
    if wrapper:
        print(
            "  It ran inside DJUST_CONFIG['sync_turn_wrapper'] (%s), which this command "
            'calls with view=None, step="state_store" and turn=None. A wrapper that reads '
            "the view or the turn must handle None (see the turn middleware guide)."
            % (wrapper if isinstance(wrapper, str) else getattr(wrapper, "__qualname__", wrapper))
        )
    print(
        "  Stopped. The saved states of the session being cleared were left in place, "
        "so every row in the store is still named by a session."
    )
    sys.exit(1)


def _print_state_store_stats(sessions: Optional[list]) -> None:
    """What the project's state store (``DJUST_STATE_STORE``, #4132) holds."""
    from djust._internal.state.automatic_state import (
        _cli_store_call,
        _kept_in_session,
        saved_state_stats,
    )
    from djust.state_store import configured_store, store_stats, store_tag

    store = configured_store()
    if store is None:
        return
    print("\n=== djust State Store ===\n")
    print(f"Store: {store_tag(store)}")
    if _kept_in_session(store):
        print("Its payloads rest in the sessions above (the sizes shown include them).")
        return
    if sessions is not None:
        held = sum(saved_state_stats(s).get("store_bytes", 0) for s in sessions)
        print(f"State held for the sessions above: {held / 1024:.2f} KB")
    # Inside the project's sync_turn_wrapper, as every store call (view=None).
    figures = _cli_store_call(store_stats)
    if figures is None:
        print("Not listed: the store reports no figures of its own (it has no stats()).")
        return
    for name, value in sorted(figures.items()):
        print(f"{name}: {value}")


def _clear_state_store(everything: bool) -> None:
    """Ask the project's state store to clear itself (``djust clear``, #4132).

    The states removed from sessions above were already deleted from it one by
    one; this sweeps what no session points at (expired or orphaned bytes)."""
    from djust._internal.state.automatic_state import _cli_store_call, _kept_in_session
    from djust.state_store import configured_store, store_clear, store_tag

    store = configured_store()
    if store is None or _kept_in_session(store):
        return
    removed = _cli_store_call(store_clear, expired_only=not everything)
    if removed is None:
        print(
            "State store %s cannot clear itself (it has no clear()): only the states "
            "removed from sessions above were deleted from it." % store_tag(store)
        )
    else:
        print("Removed %d view state(s) from the state store %s" % (removed, store_tag(store)))


def _clear_live_tasks(everything: bool) -> None:
    """Delete the records of old background tasks (:mod:`djust.live_tasks`)."""
    from django.db import DatabaseError

    from djust.live_tasks import clear_live_tasks

    try:
        removed = clear_live_tasks(everything=everything)
    except DatabaseError:
        # No migrated database: nothing was ever recorded.
        return
    if removed:
        print("Removed %d background task record(s)" % removed)


def cmd_stats(args: argparse.Namespace) -> None:
    """Show the view state saved in sessions, then the state backend's statistics."""
    setup_django()

    try:
        from djust._internal.state.automatic_state import saved_state_stats

        print("\n=== djust Saved View State (sessions) ===\n")
        sessions = _saved_state_sessions()
        if sessions is None:
            _print_unlistable_sessions()
        else:
            sizes = sorted(
                ((saved_state_stats(s), s.session_key) for s in sessions),
                key=lambda item: item[0]["bytes"],
                reverse=True,
            )
            entries = sum(stats["entries"] for stats, _ in sizes)
            total = sum(stats["bytes"] for stats, _ in sizes)
            print(f"Sessions with saved state: {len(sizes)}")
            print(f"Saved view states: {entries}")
            print(f"Total size: {total / 1024:.2f} KB")
            if sizes:
                print("\nLargest Sessions:")
                for stats, key in sizes[:5]:
                    shown = (key or "")[:8]
                    print(
                        f"  - {shown}...: {stats['entries']} state(s), "
                        f"{stats['bytes'] / 1024:.2f} KB"
                    )

        _print_state_store_stats(sessions)

        from djust.state_backends import get_backend

        backend = get_backend()

        # The backend no longer holds view state (2.0): it keeps the
        # interactive-component visibility ledger. Its figures follow.
        print("\n=== djust State Backend Statistics ===\n")

        # Basic stats
        stats = backend.get_stats()
        print(f"Backend Type: {stats.get('backend', 'unknown')}")
        print(f"Total Sessions: {stats.get('total_sessions', 0)}")

        if "oldest_session_age" in stats:
            print(f"Oldest Session: {stats['oldest_session_age']:.1f}s ago")
        if "newest_session_age" in stats:
            print(f"Newest Session: {stats['newest_session_age']:.1f}s ago")
        if "average_age" in stats:
            print(f"Average Age: {stats['average_age']:.1f}s")

        # Memory stats
        print("\n--- Memory Usage ---")
        memory_stats = backend.get_memory_stats()
        if "total_state_bytes" in memory_stats:
            print(f"Total State: {memory_stats.get('total_state_kb', 0):.2f} KB")
            print(f"Average State: {memory_stats.get('average_state_kb', 0):.2f} KB")

        if "largest_sessions" in memory_stats and memory_stats["largest_sessions"]:
            print("\nLargest Sessions:")
            for session in memory_stats["largest_sessions"][:5]:
                print(f"  - {session['key']}: {session.get('size_kb', 0):.2f} KB")

        # Compression stats (Redis only)
        if hasattr(backend, "get_compression_stats"):
            compression = backend.get_compression_stats()
            if compression.get("enabled"):
                print("\n--- Compression ---")
                print(f"Compressed: {compression.get('compressed_count', 0)} states")
                print(f"Uncompressed: {compression.get('uncompressed_count', 0)} states")
                print(f"Bytes Saved: {compression.get('total_kb_saved', 0):.2f} KB")
                print(f"Compression Rate: {compression.get('compression_rate_percent', 0):.1f}%")

        print()

    except ImportError as e:
        print(f"Error: Could not import djust modules: {e}")
        sys.exit(1)
    except Exception as e:
        from djust._internal.state.automatic_state import StoreCallFailed

        if isinstance(e, StoreCallFailed):
            _exit_on_store_call_failure(e)
        print(f"Error getting stats: {e}")
        sys.exit(1)


def cmd_health(args: argparse.Namespace) -> int:
    """Run health checks."""
    setup_django()

    try:
        from djust.state_backends import get_backend

        backend = get_backend()

        print("\n=== djust Health Check ===\n")

        health = backend.health_check()
        status = health.get("status", "unknown")

        # Status with color
        status_icon = "+" if status == "healthy" else "!"
        print(f"[{status_icon}] Backend Status: {status.upper()}")
        print(f"    Backend Type: {health.get('backend', 'unknown')}")
        print(f"    Latency: {health.get('latency_ms', 0):.2f}ms")

        if health.get("error"):
            print(f"    Error: {health['error']}")

        if health.get("details"):
            print("    Details:")
            for key, value in health["details"].items():
                print(f"      {key}: {value}")

        # Additional checks
        print("\n--- Additional Checks ---")

        # Check Rust extension
        try:
            from djust._rust import RustLiveView  # noqa: F401

            print("[+] Rust extension: Available")
        except ImportError:
            print("[!] Rust extension: Not available (performance degraded)")

        # Check optional dependencies
        try:
            import zstandard  # noqa: F401

            print("[+] zstd compression: Available")
        except ImportError:
            print("[ ] zstd compression: Not installed (pip install zstandard)")

        print()

        return 0 if status == "healthy" else 1

    except Exception as e:
        print(f"Error running health check: {e}")
        return 1


def cmd_profile(args: argparse.Namespace) -> None:
    """Show profiling statistics."""
    setup_django()

    try:
        from djust.profiler import profiler

        print("\n=== djust Profiler Statistics ===\n")

        metrics = profiler.get_metrics()

        if not metrics.get("enabled"):
            print("Profiler is currently DISABLED.")
            print("Enable it in Django settings:")
            print("  DJUST_CONFIG = {'profiler_enabled': True}")
            print("\nOr programmatically:")
            print("  from djust.profiler import profiler")
            print("  profiler.enable()")
            return

        # Summary
        summary = metrics.get("summary", {})
        if summary.get("message"):
            print(summary["message"])
            return

        print(f"Total Operations: {summary.get('total_operations', 0)}")
        print(f"Total Time: {summary.get('total_time_ms', 0):.2f}ms")
        print(f"Unique Operations: {summary.get('unique_operations', 0)}")

        # Slowest operations
        if summary.get("slowest_operations"):
            print("\nSlowest Operations (avg):")
            for op in summary["slowest_operations"]:
                print(f"  {op['name']}: {op['avg_ms']:.2f}ms")

        # Most frequent
        if summary.get("most_frequent"):
            print("\nMost Frequent Operations:")
            for op in summary["most_frequent"]:
                print(f"  {op['name']}: {op['count']} calls")

        # Detailed metrics by category
        if args.verbose:
            for category in ["rendering", "state_management", "event_handling", "other"]:
                ops = metrics.get(category, {})
                if ops:
                    print(f"\n--- {category.replace('_', ' ').title()} ---")
                    for name, data in ops.items():
                        print(f"  {name}:")
                        print(
                            f"    count: {data['count']}, avg: {data['avg_ms']:.2f}ms, "
                            f"p95: {data['p95_ms']:.2f}ms, max: {data['max_ms']:.2f}ms"
                        )

        print()

    except ImportError as e:
        print(f"Error: Could not import profiler: {e}")
        sys.exit(1)


def cmd_analyze(args: argparse.Namespace) -> None:
    """Analyze LiveView templates for optimization opportunities."""
    if not args.path:
        print("Error: Please provide a path to analyze")
        print("Usage: python -m djust.cli analyze <path>")
        sys.exit(1)

    path = args.path
    if not os.path.exists(path):
        print(f"Error: Path does not exist: {path}")
        sys.exit(1)

    print(f"\n=== djust Template Analysis: {path} ===\n")

    issues = []
    suggestions = []

    # Read the file
    if os.path.isfile(path):
        files_to_check = [path]
    else:
        files_to_check = []
        for root, dirs, files in os.walk(path):
            for f in files:
                if f.endswith(".py") or f.endswith(".html"):
                    files_to_check.append(os.path.join(root, f))

    for filepath in files_to_check:
        with open(filepath, "r") as f:
            content = f.read()
            lines = content.split("\n")

        # Check for potential issues
        for i, line in enumerate(lines, 1):
            # Large list rendering without dj-update
            if "for " in line and "in " in line and "{% for" in line:
                if (
                    "dj-update"
                    not in content[max(0, content.find(line) - 200) : content.find(line) + 200]
                ):
                    suggestions.append(
                        {
                            "file": filepath,
                            "line": i,
                            "issue": "Loop without dj-update",
                            "suggestion": 'Consider adding dj-update="append" for large lists to enable efficient updates',
                        }
                    )

            # Missing temporary_assigns
            if "class " in line and "LiveView" in line:
                class_end = content.find("\n\nclass", content.find(line))
                if class_end == -1:
                    class_end = len(content)
                class_content = content[content.find(line) : class_end]
                if "temporary_assigns" not in class_content and (
                    "items" in class_content or "messages" in class_content
                ):
                    suggestions.append(
                        {
                            "file": filepath,
                            "line": i,
                            "issue": "Large collection without temporary_assigns",
                            "suggestion": "Consider paginating or passing fewer fields; temporary_assigns empties the context copy after render (not the rendered tree)",
                        }
                    )

            # Inefficient queryset in template
            if ".all" in line or ".filter" in line:
                if ".html" in filepath:
                    issues.append(
                        {
                            "file": filepath,
                            "line": i,
                            "issue": "QuerySet evaluation in template",
                            "suggestion": "Move QuerySet evaluation to Python code for better performance",
                        }
                    )

    # Print results
    if issues:
        print("ISSUES FOUND:")
        for issue in issues:
            print(f"  [{issue['file']}:{issue['line']}] {issue['issue']}")
            print(f"    Suggestion: {issue['suggestion']}\n")

    if suggestions:
        print("SUGGESTIONS:")
        for s in suggestions:
            print(f"  [{s['file']}:{s['line']}] {s['issue']}")
            print(f"    Suggestion: {s['suggestion']}\n")

    if not issues and not suggestions:
        print("No issues or suggestions found!")

    print(f"\nAnalyzed {len(files_to_check)} file(s)")


def _print_update_notice() -> None:
    """One line about a newer release or an advisory, before scaffolding."""
    from djust import updates

    if not updates.should_check(isatty=sys.stdout.isatty()):
        return
    status = updates.check()
    message = status.message(updates.cli_install_hint()) if status else None
    if message:
        print(message + "\n")


def cmd_new(args: argparse.Namespace) -> None:
    """Create a new djust project with optional features."""
    from djust.scaffolding.generator import ScaffoldSetupError, generate_project, next_steps

    _print_update_notice()

    try:
        template = getattr(args, "template", None)
        generate_project(
            app_name=args.name,
            with_auth=getattr(args, "with_auth", False),
            with_db=getattr(args, "with_db", False),
            with_presence=getattr(args, "with_presence", False),
            with_streaming=getattr(args, "with_streaming", False),
            from_schema=getattr(args, "from_schema", None),
            auto_setup=not getattr(args, "no_setup", False),
            bare=getattr(args, "bare", False),
            template=template,
        )
    except (ValueError, ScaffoldSetupError) as e:
        print("Error: %s" % e)
        sys.exit(1)

    features = []
    if template:
        features.append("template=%s" % template)
    if getattr(args, "with_auth", False):
        features.append("auth")
    if getattr(args, "with_db", False):
        features.append("database")
    if getattr(args, "with_presence", False):
        features.append("presence")
    if getattr(args, "with_streaming", False):
        features.append("streaming")
    if getattr(args, "from_schema", None):
        features.append("schema-generated models")

    print("\nCreated djust project '%s'" % args.name)
    if features:
        print("  Features: %s" % ", ".join(features))
    print("\nNext steps:")
    for step in next_steps(
        args.name, setup_ran=not getattr(args, "no_setup", False), template=template
    ):
        print("  %s" % step)
    print("\nThen open http://127.0.0.1:8000/\n")


def cmd_init(args: argparse.Namespace) -> int:
    """Add djust to the Django project in the current directory."""
    from djust.scaffolding.init_project import InitError, format_result, init_project

    _print_update_notice()
    root = Path.cwd()
    try:
        result = init_project(
            root,
            settings_module=args.settings,
            dry_run=args.dry_run,
            install=not args.no_install,
            force=args.force,
            templates=getattr(args, "templates", False),
        )
    except InitError as e:
        print("Error: %s" % e)
        return 1
    print(format_result(result, root))
    return result.exit_code


def cmd_startapp(args: argparse.Namespace) -> None:
    """Create a new djust app with a LiveView and template."""
    name = args.name
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
        print(f"Error: '{name}' is not a valid Python identifier.")
        sys.exit(1)

    if os.path.exists(name):
        print(f"Error: Directory '{name}' already exists.")
        sys.exit(1)

    app_dir = os.path.join(os.getcwd(), name)
    template_dir = os.path.join(app_dir, "templates", name)
    os.makedirs(template_dir)

    class_name = name.replace("_", " ").title().replace(" ", "") + "View"

    # __init__.py
    _write(os.path.join(app_dir, "__init__.py"), "")

    # apps.py
    app_class = name.replace("_", " ").title().replace(" ", "") + "Config"
    _write(
        os.path.join(app_dir, "apps.py"),
        f"""from django.apps import AppConfig


class {app_class}(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "{name}"
""",
    )

    # models.py
    _write(os.path.join(app_dir, "models.py"), "")

    # views.py
    _write(
        os.path.join(app_dir, "views.py"),
        f"""from djust import LiveView
from djust.decorators import event_handler


class {class_name}(LiveView):
    template_name = "{name}/index.html"

    def mount(self, request, **kwargs):
        self.count = 0

    @event_handler()
    def increment(self, **kwargs):
        self.count += 1

    @event_handler()
    def decrement(self, **kwargs):
        self.count -= 1

    def get_context_data(self, **kwargs):
        return {{"count": self.count}}
""",
    )

    # template
    _write(
        os.path.join(template_dir, "index.html"),
        f"""<div dj-view="{name}.views.{class_name}">
  <h1>{name.replace("_", " ").title()}</h1>
  <p>Count: {{{{ count }}}}</p>
  <button dj-click="increment">+</button>
  <button dj-click="decrement">-</button>
</div>
""",
    )

    # urls.py
    _write(
        os.path.join(app_dir, "urls.py"),
        f"""from django.urls import path
from .views import {class_name}

urlpatterns = [
    path("", {class_name}.as_view(), name="{name}_index"),
]
""",
    )

    print(f"\nCreated djust app '{name}/'")
    print("\nNext steps:")
    print(f'  1. Add "{name}" to INSTALLED_APPS in settings.py')
    print(f'  2. Add "{name}.views" to LIVEVIEW_ALLOWED_MODULES in settings.py')
    print("  3. Add to urls.py:")
    print(f'     path("{name}/", include("{name}.urls"))')
    print()


def _write(filepath: str, content: str) -> None:
    """Write content to a file, creating parent directories if needed."""
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    with open(filepath, "w") as f:
        f.write(content)


def cmd_mcp(args: argparse.Namespace) -> None:
    """MCP server management."""
    if not hasattr(args, "mcp_command") or not args.mcp_command:
        print("Usage: python -m djust mcp <command>")
        print("\nCommands:")
        print("  install    Write .mcp.json for Claude Code / Cursor")
        sys.exit(0)

    if args.mcp_command == "install":
        _mcp_install()


def _mcp_install() -> None:
    """Install djust MCP server config for Claude Code / Cursor / Windsurf."""
    import shutil
    import subprocess

    # Find manage.py by walking up from cwd
    manage_py = _find_manage_py()
    if not manage_py:
        print("Error: Could not find manage.py in current or parent directories.")
        print("Run this command from within a Django project.")
        sys.exit(1)

    # Get absolute paths
    python_path = os.path.abspath(sys.executable)
    manage_path = os.path.abspath(manage_py)

    # Try `claude mcp add` first (canonical for Claude Code users)
    claude_bin = shutil.which("claude")
    if claude_bin:
        result = subprocess.run(
            [
                claude_bin,
                "mcp",
                "add",
                "--scope",
                "project",
                "djust",
                python_path,
                "--",
                manage_path,
                "djust_mcp",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            print("Registered via claude CLI: %s" % result.stdout.strip())
            print("\n  Python:    %s" % python_path)
            print("  manage.py: %s" % manage_path)
            print("\nRestart Claude Code to activate.")
            return

        # claude mcp add failed — fall through to manual .mcp.json write
        print("Warning: claude mcp add failed, writing .mcp.json directly.")

    _write_mcp_json(python_path, manage_path)


def _write_mcp_json(python_path: str, manage_path: str) -> None:
    """Write .mcp.json directly (fallback for Cursor/Windsurf or missing claude CLI)."""
    import json

    mcp_json_path = os.path.join(os.getcwd(), ".mcp.json")

    djust_entry = {
        "type": "stdio",
        "command": python_path,
        "args": [manage_path, "djust_mcp"],
    }

    # Read existing .mcp.json if present, merge to preserve other servers
    config = {}
    if os.path.exists(mcp_json_path):
        try:
            with open(mcp_json_path) as f:
                config = json.load(f)
        except (json.JSONDecodeError, ValueError):
            backup_path = mcp_json_path + ".bak"
            os.rename(mcp_json_path, backup_path)
            print("Warning: .mcp.json was malformed. Backed up to .mcp.json.bak")
            config = {}

    if "mcpServers" not in config:
        config["mcpServers"] = {}

    already_correct = config["mcpServers"].get("djust") == djust_entry
    config["mcpServers"]["djust"] = djust_entry

    with open(mcp_json_path, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")

    if already_correct:
        print("MCP configuration already up to date: %s" % mcp_json_path)
    else:
        print("Wrote MCP configuration: %s" % mcp_json_path)

    print("\n  Python:    %s" % python_path)
    print("  manage.py: %s" % manage_path)
    print("\nRestart Claude Code to activate.")


def _find_manage_py() -> Optional[str]:
    """Walk up from cwd looking for manage.py."""
    current = os.getcwd()
    while True:
        candidate = os.path.join(current, "manage.py")
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def cmd_clear(args: argparse.Namespace) -> None:
    """Remove view state saved in sessions (expired only, or all with ``--all``),
    then clear the state backend the same way."""
    setup_django()

    try:
        from djust.state_backends import get_backend

        backend = get_backend()

        if not args.force:
            print("WARNING: This will clear all LiveView session state.")
            response = input("Are you sure? (yes/no): ")
            if response.lower() != "yes":
                print("Aborted.")
                return

        from djust._internal.state.automatic_state import (
            clear_expired_saved_state,
            clear_saved_state,
        )

        sessions = _saved_state_sessions()
        if sessions is None:
            _print_unlistable_sessions()
        else:
            clear = clear_saved_state if args.all else clear_expired_saved_state
            removed = [clear(session) for session in sessions]
            print(
                "Removed %d saved view state(s) from %d session(s)"
                % (sum(removed), sum(1 for count in removed if count))
            )
        _clear_state_store(args.all)
        _clear_live_tasks(args.all)

        # Get stats before clearing
        stats_before = backend.get_stats()
        sessions_before = stats_before.get("total_sessions", 0)

        # Clear sessions
        if args.all:
            cleaned = backend.delete_all()
        else:
            cleaned = backend.cleanup_expired()

        print(f"\nCleared {cleaned} session(s)")
        print(f"Sessions before: {sessions_before}")

        stats_after = backend.get_stats()
        print(f"Sessions after: {stats_after.get('total_sessions', 0)}")

    except Exception as e:
        from djust._internal.state.automatic_state import StoreCallFailed

        if isinstance(e, StoreCallFailed):
            _exit_on_store_call_failure(e)
        print(f"Error clearing cache: {e}")
        sys.exit(1)


#: Default host the replay URL is built against. Overridable per-invocation
#: with ``--base-url`` and per-shell with ``DJUST_REPLAY_BASE_URL``.
REPLAY_DEFAULT_BASE_URL = "http://127.0.0.1:8000"

#: Only these schemes may be opened in the user's browser. A blob arrives by
#: paste from a colleague, so the CLI must never be a way to talk someone into
#: running ``djust replay`` against an arbitrary URI — see ``_replay_url``.
REPLAY_ALLOWED_SCHEMES = ("http", "https")


def _extract_blob(raw: str) -> str:
    """Return the ``djbug1.`` blob from *raw*, which may be a full replay URL.

    A teammate is as likely to paste the whole
    ``http://localhost:8000/__djust__/replay/djbug1.…`` URL as the bare blob,
    so accept both. The extracted value MUST still start with ``djbug1.`` —
    that check is what stops ``djust replay https://somewhere.example/`` from
    turning this command into "open an arbitrary URL a stranger sent me".
    """
    from djust.bug_capture import WIRE_VERSION

    candidate = raw.strip()
    if "/" in candidate:
        candidate = candidate.rstrip("/").rsplit("/", 1)[-1]
    # A pasted URL may carry a query string or fragment the route ignores.
    for separator in ("?", "#"):
        candidate = candidate.split(separator, 1)[0]

    if not candidate.startswith(WIRE_VERSION + "."):
        raise ValueError(
            "not a bug-capture blob: expected something starting with %r "
            "(or a replay URL ending in one), got %r" % (WIRE_VERSION + ".", raw)
        )
    return candidate


def _replay_url(blob: str, base_url: str) -> str:
    """Build the replay URL for *blob* under *base_url*.

    The path comes from Django's URLconf when one is available, so a project
    that mounts ``djust.urls`` under a prefix gets the right link; otherwise it
    falls back to the literal route ``djust.urls`` registers. The scheme of
    *base_url* is checked against :data:`REPLAY_ALLOWED_SCHEMES` because the
    result is handed to ``webbrowser.open``.
    """
    from urllib.parse import quote, urlsplit

    parts = urlsplit(base_url)
    if parts.scheme not in REPLAY_ALLOWED_SCHEMES:
        raise ValueError(
            "--base-url must be http:// or https:// (got %r); the URL is opened "
            "in your browser, so other schemes are refused" % (base_url,)
        )

    path = None
    try:
        from django.urls import reverse

        path = reverse("djust:bug_capture_replay", args=[blob])
    except Exception:
        # No Django settings, no URLconf, or the route isn't included — all
        # normal when running the CLI outside a project. Fall back to the
        # literal route djust.urls registers.
        path = "/__djust__/replay/" + quote(blob, safe="")

    return base_url.rstrip("/") + path


def cmd_replay(args: argparse.Namespace) -> int:
    """Open, inspect, or diff a ``djbug1.`` bug-capture blob."""
    import json

    # Decoding an inline blob needs no Django at all. A ``djbug1.store.<id>``
    # blob does (the store is read from DJUST_CONFIG), and so does the
    # URLconf lookup in _replay_url — so try to configure Django, quietly,
    # and let the specific failure surface from the operation that needs it.
    try:
        import django
        from django.conf import settings

        if not settings.configured:
            django.setup()
    except Exception as exc:  # noqa: BLE001
        # Deliberately broad and deliberately quiet. `django.setup()` runs every
        # installed app's `ready()`, so it can raise essentially anything, and
        # this CLI is documented to work OUTSIDE a project — `--inspect` on an
        # inline blob needs no Django at all. Narrowing to ImportError /
        # ImproperlyConfigured would let an unrelated app's `ready()` crash a
        # command that never needed Django, which is worse than the swallow.
        #
        # Not silent, though: the specific failure surfaces from whichever
        # operation actually required Django (the store read, or the URLconf
        # lookup in `_replay_url`), and the cause is logged here for anyone
        # who turns logging up to find out why.
        logger.debug("django.setup() skipped for `djust replay`: %s", exc)

    from djust.bug_capture import BugCapture

    try:
        blob = _extract_blob(args.blob)
        capture = BugCapture.decode(blob)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    if args.inspect:
        # ONE JSON document, so the output pipes straight into jq.
        json.dump(
            {
                "event_name": capture.event_name,
                "scrubbed_fields": capture.scrubbed_fields,
                "state_before": capture.state_before,
                "state_after": capture.state_after,
                "vdom_patches": capture.vdom_patches,
            },
            sys.stdout,
            indent=2,
            sort_keys=True,
            default=str,
        )
        sys.stdout.write("\n")
        return 0

    if args.diff:
        import difflib

        def _lines(state: object) -> list[str]:
            return json.dumps(state, indent=2, sort_keys=True, default=str).splitlines(
                keepends=True
            )

        diff = difflib.unified_diff(
            _lines(capture.state_before),
            _lines(capture.state_after),
            fromfile="state_before",
            tofile="state_after",
            n=3,
        )
        wrote = False
        for line in diff:
            sys.stdout.write(line)
            wrote = True
        if not wrote:
            # An empty unified diff is silence, which reads like a broken
            # command rather than a real answer. Say it on stderr so a
            # `djust replay --diff … > patch` still produces an empty file.
            print("state_before and state_after are identical.", file=sys.stderr)
        elif not line.endswith("\n"):
            sys.stdout.write("\n")
        return 0

    base_url = args.base_url or os.environ.get("DJUST_REPLAY_BASE_URL") or (REPLAY_DEFAULT_BASE_URL)
    try:
        url = _replay_url(blob, base_url)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    print(f"Opening {url}")
    import webbrowser

    if not webbrowser.open(url):
        print("Could not open a browser. Paste the URL above instead.")
        return 1
    return 0


DEPLOY_HELP = """\
Usage: djust deploy [<slug>] [--from-git] [--dir DIR]
       djust deploy login | logout
       djust deploy status [<slug>]
       djust deploy logs [<slug>] [--deployment ID] [--follow]

Deploy the current directory to djustlive.com.

Commands:
  djust deploy login          Log in to djustlive.com (stores token in ~/.djustlive/credentials)
  djust deploy logout         Remove stored credentials
  djust deploy status [slug]  Show deployment status (optionally for one project)
  djust deploy logs [slug]    Show the build/deploy log of the latest deployment
                              (--deployment ID for another one, --follow to stream)
  djust deploy <slug>         Deploy current directory to project <slug> (default action)
  djust deploy <slug> --from-git
                              Deploy the latest pushed commit instead of the local working tree

Environment:
  DJUST_SERVER                Override the djustlive server URL (default: https://djustlive.com)

Note:
  The project must already exist on djustlive.com. Sign up and create one
  at https://djustlive.com before your first deploy.
"""


def cmd_deploy(rest: list[str]) -> int:
    """Delegate to the Click-based deploy CLI in djust.deploy_cli."""
    try:
        from djust.deploy_cli import cli as deploy_cli
    except ImportError as e:
        # The deploy CLI's runtime deps (click, requests) ship as base
        # `djust` deps, so the most common cause of an ImportError here
        # is "user installed djust into one env but is invoking it from
        # another" (e.g. `uv run djust …` from a project whose
        # pyproject.toml doesn't list djust). Surface the real
        # underlying error instead of pointing at an obsolete extra.
        missing = getattr(e, "name", None)
        hint = (
            "\n  Hint: ensure the env running `djust` has djust + its deps\n"
            "  installed. If you're using uv:\n"
            "    uv pip install 'djust>=0.9.5'           (current env)\n"
            "    uv add 'djust>=0.9.5' && uv sync         (project env)"
        )
        if missing == "click" or missing == "requests":
            hint = (
                f"\n  '{missing}' is missing — it's a base djust dep. Reinstall:\n"
                "    uv pip install --force-reinstall 'djust>=0.9.5'"
            )
        print(f"Error: failed to import djust.deploy_cli: {e}{hint}")
        return 1

    # `djust deploy --help` / `djust deploy -h` → print our hand-written
    # umbrella help. The click subcommands have their own --help that
    # users get via `djust deploy login --help`, etc.
    if rest and rest[0] in ("-h", "--help"):
        print(DEPLOY_HELP)
        return 0

    # `djust deploy` with no args (or with flags only — `djust deploy
    # --yes`) → the guided directory-deploy flow. Walks the user through
    # login + project-create + deploy. The slug comes from
    # [tool.djust.deploy].project in pyproject.toml or an interactive
    # prompt.
    if not rest:
        argv = ["deploy-dir"]
    else:
        first = rest[0]
        if first in ("login", "logout", "status", "logs"):
            argv = rest
        elif "--from-git" in rest:
            # `djust deploy --from-git <slug>` or `djust deploy <slug> --from-git`
            # — git-based deploy. The flag is a routing switch, not an option of
            # the `deploy` subcommand, so it is dropped wherever it appears
            # (#2982: only the flag-first form used to parse).
            argv = ["deploy", *[arg for arg in rest if arg != "--from-git"]]
        elif first.startswith("-"):
            # `djust deploy --yes` / `djust deploy --no-create` etc. —
            # flags-only invocation routes to the guided directory flow,
            # same as the bare `djust deploy` case above.
            argv = ["deploy-dir", *rest]
        else:
            # `djust deploy <slug> [...]` — directory flow with explicit
            # slug. Works against the prebuilt-image pipeline (no git
            # required).
            argv = ["deploy-dir", *rest]

    try:
        deploy_cli.main(args=argv, prog_name="djust deploy", standalone_mode=False)
    except Exception as e:  # ClickException, etc.
        # Click's exceptions render themselves; everything else falls through.
        try:
            import click

            if isinstance(e, click.ClickException):
                e.show()
                return e.exit_code
            if isinstance(e, click.exceptions.Abort):
                # Without standalone mode click re-raises Ctrl-C (and EOF on
                # a prompt) as a bare Abort, which printed "Error: ".
                print("Aborted.", file=sys.stderr)
                return 130 if isinstance(e.__context__, KeyboardInterrupt) else 1
        except ImportError:
            # click isn't importable in this environment; fall through to
            # the generic error-print path below which handles `e` without
            # needing the click-aware rendering.
            pass
        print(f"Error: {e}")
        return 1
    return 0


def _bool_flag(parser: argparse.ArgumentParser, name: str, default: bool, help_text: str) -> None:
    dest = name.replace("-", "_")
    parser.add_argument(
        f"--{name}", dest=dest, action="store_true", default=default, help=help_text
    )
    parser.add_argument(f"--no-{name}", dest=dest, action="store_false", help=argparse.SUPPRESS)


def add_serve_parser(subparsers: Any) -> argparse.ArgumentParser:
    """``djust serve``: uvicorn on N event loops in one process (#3128)."""
    p: argparse.ArgumentParser = subparsers.add_parser(
        "serve",
        help="Serve an ASGI app with uvicorn on one or more event loops",
        description=(
            "Run uvicorn with --loops N event loops in one process, sharing one "
            "listening socket (free-threaded Python only for N > 1). --loops 1, "
            "the default, is plain uvicorn. See the guide 'Scaling a djust Process "
            "Across Cores'."
        ),
    )
    p.add_argument("app", help="The ASGI app, as module:attribute (e.g. mysite.asgi:application)")
    p.add_argument("--loops", type=int, default=1, help="Event loops (default 1)")
    p.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8000, help="Bind port (default 8000)")
    p.add_argument("--uds", default=None, help="Bind to a UNIX domain socket instead")
    p.add_argument("--fd", type=int, default=None, help="Bind to a socket from this descriptor")
    p.add_argument(
        "--app-dir", dest="app_dir", default="", help="Directory added to sys.path (default: .)"
    )
    p.add_argument(
        "--ws", default="auto", help="WebSocket implementation (auto, websockets, wsproto, ...)"
    )
    p.add_argument("--http", default="auto", help="HTTP implementation (auto, h11, httptools)")
    p.add_argument(
        "--loop", default="auto", help="Event loop implementation (auto, asyncio, uvloop)"
    )
    p.add_argument(
        "--lifespan", default="auto", choices=["auto", "on", "off"], help="Lifespan mode"
    )
    p.add_argument("--log-level", dest="log_level", default=None, help="Log level (uvicorn's)")
    _bool_flag(p, "access-log", True, "Access log (--no-access-log to disable)")
    _bool_flag(p, "proxy-headers", True, "Trust X-Forwarded-* from --forwarded-allow-ips")
    p.add_argument("--forwarded-allow-ips", dest="forwarded_allow_ips", default=None)
    p.add_argument("--root-path", dest="root_path", default="")
    p.add_argument(
        "--ws-per-message-deflate",
        dest="ws_per_message_deflate",
        type=lambda v: v.lower() in ("1", "true", "yes", "on"),
        default=True,
        help="permessage-deflate for WebSockets (true/false, default true)",
    )
    p.add_argument("--backlog", type=int, default=2048)
    p.add_argument("--timeout-keep-alive", dest="timeout_keep_alive", type=int, default=5)
    p.add_argument(
        "--timeout-graceful-shutdown", dest="timeout_graceful_shutdown", type=int, default=None
    )
    p.add_argument(
        "--limit-concurrency",
        dest="limit_concurrency",
        type=int,
        default=None,
        help="Max concurrent connections and tasks, per event loop",
    )
    p.add_argument(
        "--limit-max-requests",
        dest="limit_max_requests",
        type=int,
        default=None,
        help="Stop after this many requests on any one event loop (stops the process)",
    )
    p.add_argument("--ssl-keyfile", dest="ssl_keyfile", default=None)
    p.add_argument("--ssl-certfile", dest="ssl_certfile", default=None)
    p.add_argument("--ssl-keyfile-password", dest="ssl_keyfile_password", default=None)
    p.add_argument(
        "--allow-gil",
        dest="allow_gil",
        action="store_true",
        help="Allow --loops > 1 with the GIL on (for tests; no speed-up)",
    )
    return p


def cmd_serve(args: argparse.Namespace) -> int:
    """Run :func:`djust.multiloop.serve` from the command line."""
    from djust.multiloop import MultiLoopError, serve

    sys.path.insert(0, os.path.abspath(args.app_dir or "."))
    kwargs: Dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "uds": args.uds,
        "fd": args.fd,
        "ws": args.ws,
        "http": args.http,
        "loop": args.loop,
        "lifespan": args.lifespan,
        "access_log": args.access_log,
        "proxy_headers": args.proxy_headers,
        "forwarded_allow_ips": args.forwarded_allow_ips,
        "root_path": args.root_path,
        "ws_per_message_deflate": args.ws_per_message_deflate,
        "backlog": args.backlog,
        "timeout_keep_alive": args.timeout_keep_alive,
        "timeout_graceful_shutdown": args.timeout_graceful_shutdown,
        "limit_concurrency": args.limit_concurrency,
        "limit_max_requests": args.limit_max_requests,
        "ssl_keyfile": args.ssl_keyfile,
        "ssl_certfile": args.ssl_certfile,
        "ssl_keyfile_password": args.ssl_keyfile_password,
    }
    if args.log_level:
        kwargs["log_level"] = args.log_level
    try:
        return serve(args.app, loops=args.loops, allow_gil=args.allow_gil, **kwargs)
    except (MultiLoopError, ValueError) as exc:
        print(f"djust serve: {exc}", file=sys.stderr)
        return 2


def _ai_is_windows() -> bool:
    return os.name == "nt"


def _ai_windows_path_trusted(path: str) -> bool:
    from djust._windows_acl import windows_path_is_trusted

    return windows_path_is_trusted(path)


def _find_ai_manage_py() -> str | None:
    """Discover an inventory entry point within the nearest project boundary."""
    import stat

    directory = os.path.abspath(os.getcwd())
    home = os.path.realpath(os.path.expanduser("~"))
    while True:
        candidate = os.path.join(directory, "manage.py")
        if os.path.lexists(candidate):
            try:
                info = os.stat(candidate)
                parent = os.stat(directory)
            except OSError as exc:
                raise ValueError(f"rejected {candidate}: cannot stat entry point") from exc
            # Ownership and group/world mode bits only mean something on POSIX;
            # Windows reports every writable file as 0o666, so checking them
            # there would reject every entry point.
            posix = not _ai_is_windows() and hasattr(os, "getuid")
            reason = None
            if not stat.S_ISREG(info.st_mode):
                reason = "entry point is not a regular file"
            elif posix and info.st_uid != os.getuid():
                reason = "entry point owner is not the current user"
            elif posix and info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                reason = "entry point is group/world writable"
            elif posix and parent.st_mode & stat.S_IWOTH:
                reason = "containing directory is world writable"
            elif _ai_is_windows() and not _ai_windows_path_trusted(candidate):
                reason = (
                    "entry point or containing directory has untrusted Windows ownership or DACL"
                )
            elif not posix and not any(
                os.path.lexists(os.path.join(directory, marker))
                for marker in (
                    "pyproject.toml",
                    "setup.cfg",
                    "setup.py",
                    "requirements.txt",
                    ".git",
                )
            ):
                # Windows mode bits cannot establish trust in a discovered entry point.
                reason = "containing directory has no project marker"
            if reason:
                raise ValueError(f"rejected {candidate}: {reason}")
            return candidate
        if os.path.realpath(directory) == home or any(
            os.path.lexists(os.path.join(directory, marker))
            for marker in (".git", "pyproject.toml", "setup.cfg")
        ):
            return None
        parent_directory = os.path.dirname(directory)
        if parent_directory == directory:
            return None
        directory = parent_directory


def cmd_ai(rest: list[str]) -> int:
    """Resolve project settings, a nearby manage.py, or standalone discovery."""
    from django.core.management.base import CommandError

    module = os.environ.get("DJANGO_SETTINGS_MODULE")
    if module:
        import django
        from django.core.management import call_command

        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        try:
            django.setup()
        except Exception as exc:
            print(f"djust ai: could not load settings {module}: {exc}", file=sys.stderr)
            if rest and rest[0] == "inventory":
                return 2
        else:
            try:
                call_command("djust_ai", *rest)
            except CommandError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            return 0
    elif rest and rest[0] == "inventory":
        try:
            manage_py = _find_ai_manage_py()
        except ValueError as exc:
            print(
                f"djust ai: {exc}; run python manage.py djust_ai inventory directly.",
                file=sys.stderr,
            )
            return 2
        if manage_py:
            import subprocess

            return subprocess.run(
                [sys.executable, manage_py, "djust_ai", *rest], cwd=os.path.dirname(manage_py)
            ).returncode
    from djust.ai_discovery import runner

    parser = argparse.ArgumentParser(prog="djust ai")
    runner.add_subcommands(parser)
    try:
        return runner.run(vars(parser.parse_args(rest)), sys.stdout, project=False)
    except CommandError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def cmd_doctor(rest: list[str]) -> int:
    """Run ``manage.py djust_doctor`` via DJANGO_SETTINGS_MODULE or the nearest manage.py."""
    from django.core.management.base import CommandError

    module = os.environ.get("DJANGO_SETTINGS_MODULE")
    if module:
        import django
        from django.core.management import call_command

        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        try:
            django.setup()
        except Exception as exc:
            print("djust doctor: could not load settings %s: %s" % (module, exc), file=sys.stderr)
            return 2
        try:
            call_command("djust_doctor", *rest)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 0
        except CommandError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0

    try:
        manage_py = _find_ai_manage_py()
    except ValueError as exc:
        print(
            "djust doctor: %s; run `python manage.py djust_doctor` directly." % exc,
            file=sys.stderr,
        )
        return 2
    if manage_py:
        import subprocess

        return subprocess.run(
            [sys.executable, manage_py, "djust_doctor", *rest],
            cwd=os.path.dirname(manage_py),
        ).returncode

    print(
        "djust doctor: no manage.py found and DJANGO_SETTINGS_MODULE is not set.\n"
        "Run from a Django project directory or set DJANGO_SETTINGS_MODULE.",
        file=sys.stderr,
    )
    return 2


def cmd_lsp(rest: list[str]) -> int:
    """Start the djust Language Server (LSP 3.17) over stdio or TCP (#4532)."""
    from djust.lsp.__main__ import main as lsp_main

    return lsp_main(rest)


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "lsp":
        sys.exit(cmd_lsp(sys.argv[2:]))

    if len(sys.argv) >= 2 and sys.argv[1] == "ai":
        sys.exit(cmd_ai(sys.argv[2:]))

    if len(sys.argv) >= 2 and sys.argv[1] == "doctor":
        sys.exit(cmd_doctor(sys.argv[2:]))

    # `deploy` is detected before argparse so the Click subcommand owns its
    # own argv (flags, prompts, streaming output) without argparse interference.
    if len(sys.argv) >= 2 and sys.argv[1] == "deploy":
        sys.exit(cmd_deploy(sys.argv[2:]) or 0)

    parser = argparse.ArgumentParser(
        description="djust CLI - Developer tools for djust framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    subparsers.add_parser(
        "ai", help="AI capability discovery (inventory, suggest, manifest)", add_help=False
    )
    subparsers.add_parser(
        "doctor",
        help="Run djust environment and production readiness checks (`djust doctor --prod`)",
        add_help=False,
    )

    # new command (recommended)
    new_parser = subparsers.add_parser(
        "new", help="Create a new djust project with optional features"
    )
    new_parser.add_argument("name", help="Project name")
    new_parser.add_argument(
        "--template",
        dest="template",
        choices=("minimal-wsgi", "saas", "ai-chat", "crud-generic"),
        default=None,
        help="Curated 2.0 starter kit (minimal-wsgi, saas, ai-chat, crud-generic)",
    )
    new_parser.add_argument(
        "--with-auth",
        action="store_true",
        dest="with_auth",
        help="Include login/logout views and auth middleware",
    )
    new_parser.add_argument(
        "--with-db",
        action="store_true",
        dest="with_db",
        help="Include Django models, admin, and database-backed views",
    )
    new_parser.add_argument(
        "--with-presence",
        action="store_true",
        dest="with_presence",
        help="Include PresenceMixin for online user tracking",
    )
    new_parser.add_argument(
        "--with-streaming",
        action="store_true",
        dest="with_streaming",
        help="Include StreamingMixin for real-time stream updates",
    )
    new_parser.add_argument(
        "--from-schema",
        dest="from_schema",
        metavar="SCHEMA_FILE",
        help="Path to a JSON schema file describing models",
    )
    new_parser.add_argument(
        "--bare",
        action="store_true",
        help="Placeholder page instead of the themed demo",
    )
    new_parser.add_argument(
        "--no-setup",
        action="store_true",
        dest="no_setup",
        help="Skip automatic venv/install/migrate setup",
    )

    init_parser = subparsers.add_parser(
        "init", help="Add djust to the Django project in the current directory"
    )
    init_parser.add_argument("--settings", help="Settings module (default: read from manage.py)")
    init_parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="Show the changes without writing"
    )
    init_parser.add_argument(
        "--no-install", action="store_true", dest="no_install", help="Skip installing packages"
    )
    init_parser.add_argument(
        "--force", action="store_true", help="Edit files even if they have uncommitted changes"
    )
    init_parser.add_argument(
        "--templates",
        action="store_true",
        help="Also put DjustTemplateBackend first in TEMPLATES (default: only report it)",
    )

    # startproject was removed in 2.0: parse it only to name its replacement.
    sp_parser = subparsers.add_parser("startproject", help="removed: use `djust new`")
    sp_parser.add_argument("name", nargs="?")

    # startapp command
    sa_parser = subparsers.add_parser("startapp", help="Create a new djust app with LiveView")
    sa_parser.add_argument("name", help="App name")

    # stats command
    subparsers.add_parser(
        "stats", help="Show the view state saved in sessions and state backend statistics"
    )

    # health command
    subparsers.add_parser("health", help="Run health checks")

    # profile command
    profile_parser = subparsers.add_parser("profile", help="Show profiling statistics")
    profile_parser.add_argument(
        "-v", "--verbose", action="store_true", help="Show detailed metrics"
    )

    # analyze command
    analyze_parser = subparsers.add_parser("analyze", help="Analyze templates for optimization")
    analyze_parser.add_argument("path", nargs="?", help="Path to analyze")

    # mcp command group
    mcp_parser = subparsers.add_parser("mcp", help="MCP server management")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command")
    mcp_sub.add_parser("install", help="Write .mcp.json for Claude Code / Cursor")

    # deploy command (intercepted before argparse — listed here for --help discovery)
    subparsers.add_parser(
        "deploy",
        help="Deploy current directory to djustlive.com (run `djust deploy --help`)",
        add_help=False,
    )

    # replay command (B7 iter C, #1561)
    replay_parser = subparsers.add_parser(
        "replay", help="Open, inspect, or diff a djbug1. bug-capture blob"
    )
    replay_parser.add_argument(
        "blob",
        help="A djbug1.<base64> / djbug1.store.<id> blob, or a full replay URL",
    )
    replay_mode = replay_parser.add_mutually_exclusive_group()
    replay_mode.add_argument(
        "--inspect",
        action="store_true",
        help="Print the decoded capture as one JSON document (pipe to jq)",
    )
    replay_mode.add_argument(
        "--diff",
        action="store_true",
        help="Print a unified diff of state_before against state_after",
    )
    replay_parser.add_argument(
        "--base-url",
        dest="base_url",
        metavar="URL",
        help=(
            "Host to build the replay URL against "
            f"(default: $DJUST_REPLAY_BASE_URL, else {REPLAY_DEFAULT_BASE_URL})"
        ),
    )

    # serve command (#3128)
    add_serve_parser(subparsers)

    # clear command
    clear_parser = subparsers.add_parser(
        "clear", help="Remove view state saved in sessions and clear the state backend"
    )
    clear_parser.add_argument("-f", "--force", action="store_true", help="Skip confirmation prompt")
    clear_parser.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="Remove all saved view state and backend sessions (not just expired)",
    )

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command == "startproject":
        print(
            "djust startproject was removed in djust 2.0: use `djust new <name>`. "
            "See https://docs.djust.org/guides/migrating-to-2.0/",
            file=sys.stderr,
        )
        sys.exit(2)

    # Execute command
    commands = {
        "new": cmd_new,
        "init": cmd_init,
        "startapp": cmd_startapp,
        "stats": cmd_stats,
        "health": cmd_health,
        "profile": cmd_profile,
        "analyze": cmd_analyze,
        "mcp": cmd_mcp,
        "replay": cmd_replay,
        "clear": cmd_clear,
        "serve": cmd_serve,
    }

    if args.command in commands:
        result = commands[args.command](args)
        sys.exit(result if result else 0)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
