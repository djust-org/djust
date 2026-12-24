"""
Management command for djust environment health checks.

Performs runtime diagnostics to catch common configuration issues:
Rust extension, Python/Django versions, Channels, Redis, templates,
static files, routing, and ASGI server availability.

Usage:
    python manage.py djust_doctor             # Pretty output
    python manage.py djust_doctor --json      # JSON output for CI
    python manage.py djust_doctor --quiet     # Exit code only (0=pass, 1=warn, 2=fail)
    python manage.py djust_doctor --check rust  # Run a single check
    python manage.py djust_doctor --verbose   # Include timing and extra detail
"""

import json as json_module
from typing import Any, Callable, Optional
import logging
import sys
import time

from django.core.management.base import CommandParser, BaseCommand

logger = logging.getLogger(__name__)

# Probe timeout in seconds for network checks (e.g., Redis)
_PROBE_TIMEOUT = 2

# The oldest Django djust supports: the major.minor of pyproject.toml's
# ``Django>=`` requirement (python/tests/test_management_doctor.py keeps the
# two in step).
_DJANGO_FLOOR = (5, 2)


class _CheckResult:
    """Result of a single diagnostic check."""

    OK = "OK"
    INFO = "INFO"
    WARN = "WARN"
    FAIL = "FAIL"

    __slots__ = ("name", "category", "status", "message", "detail", "elapsed_ms")

    def __init__(
        self,
        name: str,
        category: str,
        status: str,
        message: str,
        detail: str = "",
        elapsed_ms: float = 0.0,
    ) -> None:
        self.name = name
        self.category = category
        self.status = status
        self.message = message
        self.detail = detail
        self.elapsed_ms = elapsed_ms

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "category": self.category,
            "status": self.status,
            "message": self.message,
        }
        if self.detail:
            d["detail"] = self.detail
        if self.elapsed_ms:
            d["elapsed_ms"] = round(self.elapsed_ms, 2)
        return d


def _timed(fn: "Callable[[], Optional[_CheckResult]]") -> "Optional[_CheckResult]":
    """Measure wall-clock time of a check function (returns elapsed_ms)."""
    start = time.monotonic()
    result = fn()
    if result is not None:
        elapsed = (time.monotonic() - start) * 1000
        result.elapsed_ms = elapsed
    return result


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def check_djust_version() -> "_CheckResult":
    """Display djust version."""
    try:
        import djust

        ver = getattr(djust, "__version__", "unknown")
        return _CheckResult("djust_version", "versions", _CheckResult.OK, "djust %s" % ver)
    except ImportError:
        return _CheckResult(
            "djust_version",
            "versions",
            _CheckResult.FAIL,
            "djust package not installed",
        )


def check_python_version() -> "_CheckResult":
    """Check Python version."""
    vi = sys.version_info
    ver = "%d.%d.%d" % (vi[0], vi[1], vi[2])
    if vi < (3, 12):
        status = _CheckResult.FAIL
        msg = "Python %s (>= 3.12 required)" % ver
    else:
        status = _CheckResult.OK
        msg = "Python %s" % ver
    return _CheckResult("python_version", "versions", status, msg)


def check_django_version() -> "_CheckResult":
    """Check Django version."""
    import django

    ver = "%d.%d.%d" % django.VERSION[:3]
    if django.VERSION[:2] < _DJANGO_FLOOR:
        return _CheckResult(
            "django_version",
            "versions",
            _CheckResult.WARN,
            "Django %s (>= %d.%d required)" % ((ver,) + _DJANGO_FLOOR),
        )
    return _CheckResult("django_version", "versions", _CheckResult.OK, "Django %s" % ver)


def check_rust_extension() -> "_CheckResult":
    """Check if the Rust extension is importable."""
    try:
        from djust._rust import render_template  # noqa: F401

        # Try to get Rust core version if available. ``version`` is an
        # optional export not declared in ``_rust.pyi``; guarded at runtime.
        try:
            from djust._rust import version as rust_version  # type: ignore[attr-defined]

            ver = rust_version()
        except (ImportError, AttributeError):
            ver = "loaded"
        return _CheckResult(
            "rust_extension",
            "versions",
            _CheckResult.OK,
            "Rust extension loaded (%s)" % ver,
        )
    except ImportError as exc:
        return _CheckResult(
            "rust_extension",
            "versions",
            _CheckResult.FAIL,
            "Rust extension not loaded",
            detail="ImportError: %s\nRun 'make build' or 'maturin develop' to compile." % exc,
        )


def check_channels_installed() -> "_CheckResult":
    """Check if Django Channels is installed."""
    try:
        import channels  # noqa: F401

        ver = getattr(channels, "__version__", "unknown")
        return _CheckResult(
            "channels_installed",
            "infrastructure",
            _CheckResult.OK,
            "Django Channels %s" % ver,
        )
    except ImportError:
        return _CheckResult(
            "channels_installed",
            "infrastructure",
            _CheckResult.FAIL,
            "Django Channels not installed",
            detail="pip install channels",
        )


def check_asgi_configured() -> "_CheckResult":
    """Check ASGI_APPLICATION setting."""
    from django.conf import settings

    val = getattr(settings, "ASGI_APPLICATION", None)
    if not val:
        return _CheckResult(
            "asgi_configured",
            "infrastructure",
            _CheckResult.FAIL,
            "ASGI_APPLICATION not set in settings",
            detail="Add ASGI_APPLICATION = 'myproject.asgi.application' to settings.py",
        )
    return _CheckResult(
        "asgi_configured",
        "infrastructure",
        _CheckResult.OK,
        "ASGI_APPLICATION configured",
    )


def check_channel_layers() -> "_CheckResult":
    """Check CHANNEL_LAYERS setting."""
    from django.conf import settings

    layers = getattr(settings, "CHANNEL_LAYERS", None)
    if not layers:
        return _CheckResult(
            "channel_layers",
            "infrastructure",
            _CheckResult.FAIL,
            "CHANNEL_LAYERS not configured",
            detail="Add CHANNEL_LAYERS to settings.py (InMemoryChannelLayer for dev, Redis for production).",
        )
    default = layers.get("default", {})
    backend = default.get("BACKEND", "")
    if "InMemory" in backend:
        return _CheckResult(
            "channel_layers",
            "infrastructure",
            _CheckResult.INFO,
            "CHANNEL_LAYERS configured (InMemoryChannelLayer)",
            detail="Using InMemoryChannelLayer -- switch to Redis for production.",
        )
    return _CheckResult(
        "channel_layers",
        "infrastructure",
        _CheckResult.OK,
        "CHANNEL_LAYERS configured (%s)" % backend.rsplit(".", 1)[-1],
    )


def _redact_redis_url(url: str) -> str:
    """Mask the password in a redis URL's userinfo for display."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable redis URL>"
    if parts.password is None:
        return url
    userinfo, _, hostinfo = parts.netloc.rpartition("@")
    user = userinfo.split(":", 1)[0]
    return urlunsplit(parts._replace(netloc="%s:***@%s" % (user, hostinfo)))


def check_redis() -> "Optional[_CheckResult]":
    """If CHANNEL_LAYERS uses Redis, attempt a ping."""
    from django.conf import settings

    layers = getattr(settings, "CHANNEL_LAYERS", None)
    if not layers:
        return None  # skip: channel_layers check already fails
    default = layers.get("default", {})
    backend = default.get("BACKEND", "")
    if "Redis" not in backend:
        return None  # Not using Redis; skip

    # channels_redis falls back to localhost:6379 for a missing or empty list.
    hosts = default.get("CONFIG", {}).get("hosts") or [("localhost", 6379)]
    host = hosts[0]
    # The dict form ({"address": url, "socket_timeout": 20}) is what the
    # deployment guide recommends (#3199); probe the address it names.
    if isinstance(host, dict) and isinstance(host.get("address"), str):
        host_label = _redact_redis_url(host["address"])
    elif isinstance(host, dict) and "host" in host:
        host_label = "%s:%s" % (host["host"], host.get("port", 6379))
    elif isinstance(host, str):
        host_label = _redact_redis_url(host)
    elif isinstance(host, dict):
        host_label = "dict host"  # never echo a dict that may hold a password
    else:
        host_label = str(host)

    try:
        import redis as redis_lib

        if isinstance(host, (list, tuple)):
            r = redis_lib.Redis(host=host[0], port=host[1], socket_timeout=_PROBE_TIMEOUT)
        elif isinstance(host, str):
            r = redis_lib.from_url(host, socket_timeout=_PROBE_TIMEOUT)
        elif isinstance(host, dict) and isinstance(host.get("address"), str):
            r = redis_lib.from_url(host["address"], socket_timeout=_PROBE_TIMEOUT)
        elif isinstance(host, dict) and "host" in host:
            r = redis_lib.Redis(
                host=host["host"], port=host.get("port", 6379), socket_timeout=_PROBE_TIMEOUT
            )
        else:
            # A sentinel dict or an unknown shape: pinging localhost would
            # report on a server the app never uses.
            return _CheckResult(
                "redis",
                "infrastructure",
                _CheckResult.WARN,
                "Redis host form not probed (%s)" % host_label,
                detail="djust doctor probes URL, (host, port) and address/host dict hosts.",
            )
        r.ping()
        return _CheckResult(
            "redis",
            "infrastructure",
            _CheckResult.OK,
            "Redis connected (%s)" % host_label,
        )
    except ImportError:
        return _CheckResult(
            "redis",
            "infrastructure",
            _CheckResult.WARN,
            "redis-py not installed; cannot verify Redis connectivity",
            detail="pip install redis",
        )
    except Exception as exc:
        return _CheckResult(
            "redis",
            "infrastructure",
            _CheckResult.FAIL,
            "Redis connection failed (%s)" % host_label,
            detail=str(exc),
        )


def check_template_dirs() -> "_CheckResult":
    """Check that configured template directories exist."""
    from django.conf import settings
    import os

    templates = getattr(settings, "TEMPLATES", [])
    if not templates:
        return _CheckResult(
            "template_dirs",
            "templates",
            _CheckResult.WARN,
            "No TEMPLATES configured",
        )

    issues = []
    ok_dirs = []
    for engine in templates:
        for d in engine.get("DIRS", []):
            if os.path.isdir(d):
                count = sum(
                    1
                    for _root, _dirs, files in os.walk(d)
                    for f in files
                    if f.endswith((".html", ".txt"))
                )
                ok_dirs.append("%s (%d templates)" % (d, count))
            else:
                issues.append(str(d))

    if issues:
        return _CheckResult(
            "template_dirs",
            "templates",
            _CheckResult.WARN,
            "Template directory missing: %s" % ", ".join(issues),
        )
    if ok_dirs:
        return _CheckResult(
            "template_dirs",
            "templates",
            _CheckResult.OK,
            "Template directories OK (%d dirs)" % len(ok_dirs),
            detail="; ".join(ok_dirs),
        )
    return _CheckResult(
        "template_dirs",
        "templates",
        _CheckResult.OK,
        "No explicit DIRS (using app_directories loader)",
    )


def check_rust_render() -> "_CheckResult":
    """Render a trivial template through the Rust engine."""
    try:
        from djust._rust import render_template

        start = time.monotonic()
        result = render_template("<p>{{ greeting }}</p>", {"greeting": "hello"})
        elapsed = (time.monotonic() - start) * 1000
        if "hello" in result:
            return _CheckResult(
                "rust_render",
                "templates",
                _CheckResult.OK,
                "Rust template render: success (%.1fms)" % elapsed,
            )
        return _CheckResult(
            "rust_render",
            "templates",
            _CheckResult.FAIL,
            "Rust template render returned unexpected output",
            detail="Got: %s" % result[:200],
        )
    except ImportError:
        return _CheckResult(
            "rust_render",
            "templates",
            _CheckResult.FAIL,
            "Rust extension not available for render test",
        )
    except Exception as exc:
        return _CheckResult(
            "rust_render",
            "templates",
            _CheckResult.FAIL,
            "Rust template render failed",
            detail=str(exc),
        )


def check_static_files() -> "_CheckResult":
    """Check that djust/client.js is findable via staticfiles."""
    try:
        from django.contrib.staticfiles.finders import find

        result = find("djust/client.js")
        if result:
            return _CheckResult(
                "static_files",
                "static",
                _CheckResult.OK,
                "djust/client.js found via staticfiles finders",
            )
        return _CheckResult(
            "static_files",
            "static",
            _CheckResult.FAIL,
            "djust/client.js not found via staticfiles finders",
            detail="Ensure 'djust' is in INSTALLED_APPS and STATICFILES_FINDERS includes AppDirectoriesFinder.",
        )
    except Exception as exc:
        return _CheckResult(
            "static_files",
            "static",
            _CheckResult.FAIL,
            "Static file check error",
            detail=str(exc),
        )


def check_asgi_server() -> "_CheckResult":
    """Check if daphne or uvicorn is installed."""
    servers = []
    try:
        import daphne  # noqa: F401

        servers.append("daphne")
    except ImportError:
        pass  # daphne not installed
    try:
        import uvicorn  # noqa: F401

        servers.append("uvicorn")
    except ImportError:
        pass  # uvicorn not installed

    if servers:
        return _CheckResult(
            "asgi_server",
            "routing",
            _CheckResult.OK,
            "%s installed (ASGI server)" % ", ".join(servers),
        )
    return _CheckResult(
        "asgi_server",
        "routing",
        _CheckResult.WARN,
        "No ASGI server found (install uvicorn or daphne)",
        detail="pip install 'uvicorn[standard]'  # or: pip install 'djust[daphne]'",
    )


# Registry of all checks (name -> callable). Order matters for output.
_ALL_CHECKS = [
    ("djust_version", check_djust_version),
    ("python_version", check_python_version),
    ("django_version", check_django_version),
    ("rust_extension", check_rust_extension),
    ("channels_installed", check_channels_installed),
    ("asgi_configured", check_asgi_configured),
    ("channel_layers", check_channel_layers),
    ("redis", check_redis),
    ("template_dirs", check_template_dirs),
    ("rust_render", check_rust_render),
    ("static_files", check_static_files),
    ("asgi_server", check_asgi_server),
]


class Command(BaseCommand):
    help = "Run djust environment health checks"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            help="Output results as JSON",
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            help="Exit code only (0=pass, 1=warn, 2=fail)",
        )
        parser.add_argument(
            "--check",
            type=str,
            default=None,
            help="Run a single check by name (e.g., --check redis)",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Include timing and extra detail",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        use_json = options["json"]
        quiet = options["quiet"]
        single = options.get("check")
        verbose = options.get("verbose", False)

        results = []
        for name, fn in _ALL_CHECKS:
            if single and name != single:
                continue
            result = _timed(fn)
            if result is not None:
                results.append(result)

        if single and not results:
            # Unknown check name
            known = [n for n, _ in _ALL_CHECKS]
            self.stderr.write("Unknown check: %s\nAvailable: %s" % (single, ", ".join(known)))
            return

        # Determine overall status
        has_fail = any(r.status == _CheckResult.FAIL for r in results)
        has_warn = any(r.status == _CheckResult.WARN for r in results)

        if quiet:
            # Exit code only
            pass
        elif use_json:
            output = {
                "status": "fail" if has_fail else ("warn" if has_warn else "pass"),
                "checks": [r.to_dict() for r in results],
            }
            self.stdout.write(json_module.dumps(output, indent=2))
        else:
            self._pretty_output(results, verbose)

        # Set exit code
        if has_fail:
            raise SystemExit(2)
        if has_warn:
            raise SystemExit(1)

    def _pretty_output(self, results: list["_CheckResult"], verbose: bool) -> None:
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("djust doctor"))
        self.stdout.write(self.style.MIGRATE_HEADING("============"))
        self.stdout.write("")

        # Group by category
        categories = []
        seen = set()
        for r in results:
            if r.category not in seen:
                categories.append(r.category)
                seen.add(r.category)

        pass_count = 0
        total_count = 0

        for cat in categories:
            cat_results = [r for r in results if r.category == cat]
            self.stdout.write("  [%s]" % cat.upper())

            for r in cat_results:
                total_count += 1
                label_style = self._status_style(r.status)
                timing = ""
                if verbose and r.elapsed_ms:
                    timing = " (%.1fms)" % r.elapsed_ms

                line = "  %s  %s%s" % (label_style, r.message, timing)
                self.stdout.write(line)

                if r.detail and (verbose or r.status in (_CheckResult.FAIL, _CheckResult.WARN)):
                    for detail_line in r.detail.split("\n"):
                        self.stdout.write("        %s" % detail_line)

                if r.status in (_CheckResult.OK, _CheckResult.INFO):
                    pass_count += 1

            self.stdout.write("")

        self.stdout.write("  " + "-" * 58)
        if pass_count == total_count:
            self.stdout.write(self.style.SUCCESS("  All %d checks passed." % total_count))
        else:
            failed = total_count - pass_count
            self.stdout.write(
                "  %d/%d checks passed, %d issue(s)." % (pass_count, total_count, failed)
            )
        self.stdout.write("")

    def _status_style(self, status: str) -> str:
        if status == _CheckResult.OK:
            return str(self.style.SUCCESS("OK  "))
        if status == _CheckResult.INFO:
            return str(self.style.HTTP_INFO("INFO"))
        if status == _CheckResult.WARN:
            return str(self.style.WARNING("WARN"))
        return str(self.style.ERROR("FAIL"))
