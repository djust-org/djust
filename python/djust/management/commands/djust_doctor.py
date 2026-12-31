"""
Management command for djust environment health checks.

Performs runtime diagnostics to catch common configuration issues:
Rust extension, Python/Django versions, Channels, Redis, templates,
static files, routing, and ASGI server availability.

With ``--prod``, also audits production readiness: ``DJUST_CONFIG``,
Redis reachability and timeouts, ``DJUST_ALLOWED_ORIGINS`` / ``ALLOWED_HOSTS``,
reverse-proxy WebSocket/SSL headers, Content-Security-Policy, session engine,
and Django Tasks worker readiness.

Usage:
    python manage.py djust_doctor             # Pretty output
    python manage.py djust_doctor --prod      # Include production readiness audit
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


def _is_http_only_mode() -> bool:
    """Return True when ``DJUST_CONFIG`` explicitly runs in HTTP-only/WSGI mode."""
    from django.conf import settings

    raw = getattr(settings, "DJUST_CONFIG", None)
    return isinstance(raw, dict) and raw.get("use_websocket") is False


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
        if _is_http_only_mode():
            return _CheckResult(
                "channels_installed",
                "infrastructure",
                _CheckResult.INFO,
                "Django Channels not installed (optional in HTTP-only/WSGI mode)",
            )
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
        if _is_http_only_mode():
            return _CheckResult(
                "asgi_configured",
                "infrastructure",
                _CheckResult.INFO,
                "ASGI_APPLICATION not set (running in HTTP-only/WSGI mode)",
            )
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
        if _is_http_only_mode():
            return _CheckResult(
                "channel_layers",
                "infrastructure",
                _CheckResult.INFO,
                "CHANNEL_LAYERS not set (optional in HTTP-only/WSGI mode)",
            )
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
    if _is_http_only_mode():
        return _CheckResult(
            "asgi_server",
            "routing",
            _CheckResult.INFO,
            "No ASGI server installed (optional in HTTP-only/WSGI mode; use Gunicorn/uWSGI)",
        )
    return _CheckResult(
        "asgi_server",
        "routing",
        _CheckResult.WARN,
        "No ASGI server found (install uvicorn or daphne)",
        detail="pip install 'uvicorn[standard]'  # or: pip install 'djust[daphne]'",
    )


# ---------------------------------------------------------------------------
# Production readiness checks (--prod) (#4523)
# ---------------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "testserver"})


def check_prod_djust_config() -> "_CheckResult":
    """Audit DEBUG, SECRET_KEY, DJUST_CONFIG keys, STATE_BACKEND, and allowed modules."""
    from django.conf import settings

    from djust._config_keys import unknown_key_problems

    failures: list[str] = []
    warnings: list[str] = []

    if getattr(settings, "DEBUG", False):
        failures.append("DEBUG=True (must be False in production).")

    secret_key = str(getattr(settings, "SECRET_KEY", "") or "")
    if not secret_key or secret_key.startswith("django-insecure-") or len(secret_key) < 32:
        failures.append("SECRET_KEY is missing, short (<32 chars), or uses django-insecure-.")

    raw_cfg = getattr(settings, "DJUST_CONFIG", None)
    if raw_cfg is not None and not isinstance(raw_cfg, dict):
        failures.append("DJUST_CONFIG must be a dict (got %s)." % type(raw_cfg).__name__)
    elif isinstance(raw_cfg, dict):
        for problem in unknown_key_problems(raw_cfg):
            warnings.append(problem)
        backend = raw_cfg.get("STATE_BACKEND", "memory")
        if backend not in ("memory", "redis"):
            failures.append(
                "DJUST_CONFIG['STATE_BACKEND'] is %r (expected 'memory' or 'redis')." % backend
            )
        elif backend == "redis" and not raw_cfg.get("REDIS_URL"):
            warnings.append(
                "STATE_BACKEND='redis' without DJUST_CONFIG['REDIS_URL'] (falls back to localhost)."
            )

    allowed_modules = getattr(settings, "LIVEVIEW_ALLOWED_MODULES", None)
    if not allowed_modules:
        warnings.append(
            "LIVEVIEW_ALLOWED_MODULES is empty/unset; list your app view modules explicitly."
        )

    if failures:
        return _CheckResult(
            "prod_djust_config",
            "production",
            _CheckResult.FAIL,
            "Production config has %d critical issue(s)" % len(failures),
            detail="\n".join(failures + warnings),
        )
    if warnings:
        return _CheckResult(
            "prod_djust_config",
            "production",
            _CheckResult.WARN,
            "Production config has %d warning(s)" % len(warnings),
            detail="\n".join(warnings),
        )
    mode_label = "HTTP-only/WSGI" if _is_http_only_mode() else "WebSocket/ASGI"
    return _CheckResult(
        "prod_djust_config",
        "production",
        _CheckResult.OK,
        "DJUST_CONFIG and core production settings OK (%s)" % mode_label,
    )


def _probe_redis_target(target: Any) -> tuple[str, str, Optional[str]]:
    """Probe a Redis target (URL, (host, port), or dict). Returns (status, label, detail)."""
    if isinstance(target, dict) and isinstance(target.get("address"), str):
        label = _redact_redis_url(target["address"])
    elif isinstance(target, dict) and "host" in target:
        label = "%s:%s" % (target["host"], target.get("port", 6379))
    elif isinstance(target, str):
        label = _redact_redis_url(target)
    elif isinstance(target, (list, tuple)) and len(target) >= 2:
        label = "%s:%s" % (target[0], target[1])
    elif isinstance(target, dict):
        return (
            _CheckResult.WARN,
            "dict host",
            "Redis host form not directly probeable (e.g. sentinel dict).",
        )
    else:
        return (_CheckResult.WARN, str(target), "Unsupported Redis host specification.")

    try:
        import redis as redis_lib

        if isinstance(target, (list, tuple)):
            client = redis_lib.Redis(host=target[0], port=target[1], socket_timeout=_PROBE_TIMEOUT)
        elif isinstance(target, str):
            client = redis_lib.from_url(target, socket_timeout=_PROBE_TIMEOUT)
        elif isinstance(target, dict) and isinstance(target.get("address"), str):
            client = redis_lib.from_url(target["address"], socket_timeout=_PROBE_TIMEOUT)
        else:
            client = redis_lib.Redis(
                host=target["host"],
                port=target.get("port", 6379),
                socket_timeout=_PROBE_TIMEOUT,
            )
        client.ping()
        return (_CheckResult.OK, label, None)
    except ImportError:
        return (_CheckResult.WARN, label, "redis-py is not installed (pip install redis).")
    except Exception as exc:
        return (_CheckResult.FAIL, label, str(exc))


def check_prod_redis() -> "_CheckResult":
    """Audit Redis reachability and channels_redis socket_timeout across channel layers and state backend."""
    from django.conf import settings

    raw_cfg = getattr(settings, "DJUST_CONFIG", None)
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    layers = getattr(settings, "CHANNEL_LAYERS", None) or {}
    default_layer = layers.get("default", {}) if isinstance(layers, dict) else {}
    layer_backend = str(default_layer.get("BACKEND", "") or "")
    state_backend = cfg.get("STATE_BACKEND", "memory")

    targets: list[tuple[str, Any]] = []
    warnings: list[str] = []
    failures: list[str] = []
    ok_labels: list[str] = []

    if "Redis" in layer_backend:
        hosts = default_layer.get("CONFIG", {}).get("hosts") or [("localhost", 6379)]
        first_host = hosts[0]
        targets.append(("CHANNEL_LAYERS", first_host))
        timeout = first_host.get("socket_timeout") if isinstance(first_host, dict) else None
        if not isinstance(timeout, (int, float)) or timeout <= 5:
            warnings.append(
                "CHANNEL_LAYERS Redis host should set socket_timeout > 5 (recommended: 20) "
                "to avoid redis-py 8's 5s default dropping idle WebSockets."
            )
    elif not _is_http_only_mode():
        if "InMemory" in layer_backend:
            warnings.append(
                "CHANNEL_LAYERS uses InMemoryChannelLayer (single-process only). "
                "Switch to channels_redis.core.RedisChannelLayer for multi-worker deploys."
            )
        elif not layer_backend:
            warnings.append(
                "CHANNEL_LAYERS is not configured; cross-process server push and presence require Redis."
            )

    if state_backend == "redis":
        redis_url = cfg.get("REDIS_URL") or "redis://localhost:6379/0"
        targets.append(("STATE_BACKEND", redis_url))

    if not targets:
        if warnings:
            return _CheckResult(
                "prod_redis",
                "production",
                _CheckResult.WARN,
                "Redis not configured for production scaling",
                detail="\n".join(warnings),
            )
        return _CheckResult(
            "prod_redis",
            "production",
            _CheckResult.INFO,
            "HTTP-only/WSGI mode: Redis not required until scaling to SSE/WebSockets",
        )

    for source, target in targets:
        status, label, detail = _probe_redis_target(target)
        if status == _CheckResult.OK:
            ok_labels.append("%s (%s)" % (source, label))
        elif status == _CheckResult.FAIL:
            failures.append("%s (%s): %s" % (source, label, detail or "unreachable"))
        else:
            warnings.append("%s (%s): %s" % (source, label, detail or "not probed"))

    if failures:
        return _CheckResult(
            "prod_redis",
            "production",
            _CheckResult.FAIL,
            "Redis unreachable (%d endpoint(s) failed)" % len(failures),
            detail="\n".join(failures + warnings),
        )
    if warnings:
        return _CheckResult(
            "prod_redis",
            "production",
            _CheckResult.WARN,
            "Redis reachable with %d warning(s)" % len(warnings),
            detail="\n".join(warnings),
        )
    return _CheckResult(
        "prod_redis",
        "production",
        _CheckResult.OK,
        "Redis reachable: %s" % ", ".join(ok_labels),
    )


def check_prod_origins() -> "_CheckResult":
    """Audit ALLOWED_HOSTS, DJUST_ALLOWED_ORIGINS, CSRF_TRUSTED_ORIGINS, and missing-origin policy."""
    from django.conf import settings

    from djust.security.origin import _parse_origin, missing_origin_allowed, trusted_origins

    failures: list[str] = []
    warnings: list[str] = []

    allowed_hosts = list(getattr(settings, "ALLOWED_HOSTS", None) or [])
    proxy_trusted = bool(getattr(settings, "DJUST_TRUSTED_PROXIES", None)) and bool(
        getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
    )
    if not allowed_hosts:
        failures.append("ALLOWED_HOSTS is empty.")
    elif "*" in allowed_hosts and not proxy_trusted:
        failures.append(
            "ALLOWED_HOSTS contains '*' without both DJUST_TRUSTED_PROXIES and SECURE_PROXY_SSL_HEADER."
        )
    elif all(str(h).lower() in _LOOPBACK_HOSTS for h in allowed_hosts):
        warnings.append(
            "ALLOWED_HOSTS only lists localhost/loopback addresses (%s)." % ", ".join(allowed_hosts)
        )

    origins = trusted_origins()
    for entry in origins:
        if not isinstance(entry, str):
            failures.append("Trusted origin %r is not a string." % (entry,))
            continue
        candidate = entry.replace("://*.", "://", 1) if "://*." in entry else entry
        parsed = _parse_origin(candidate)
        if parsed is None:
            failures.append(
                "Malformed origin %r (expected full scheme://host[:port], e.g. 'https://app.example.com')."
                % entry
            )
        elif parsed[0] == "http" and parsed[1] not in _LOOPBACK_HOSTS:
            warnings.append("Non-HTTPS origin %r in trusted origins." % entry)

    if missing_origin_allowed():
        warnings.append(
            "DJUST_ALLOW_MISSING_ORIGIN=True accepts WebSocket/SSE requests without an Origin header."
        )

    if not origins and not _is_http_only_mode():
        warnings.append(
            "Neither DJUST_ALLOWED_ORIGINS nor CSRF_TRUSTED_ORIGINS is set; set your public "
            "https:// origin(s) for reverse-proxied WebSocket and SSE handshakes."
        )

    if failures:
        return _CheckResult(
            "prod_origins",
            "production",
            _CheckResult.FAIL,
            "Origin / host allowlist has %d error(s)" % len(failures),
            detail="\n".join(failures + warnings),
        )
    if warnings:
        return _CheckResult(
            "prod_origins",
            "production",
            _CheckResult.WARN,
            "Origin / host allowlist has %d warning(s)" % len(warnings),
            detail="\n".join(warnings),
        )
    return _CheckResult(
        "prod_origins",
        "production",
        _CheckResult.OK,
        "Hosts and trusted origins OK (%d origin(s))" % len(origins),
    )


def check_prod_proxy_headers() -> "_CheckResult":
    """Audit reverse-proxy SSL/Host headers and ASGI WebSocket origin validation."""
    from django.conf import settings

    failures: list[str] = []
    warnings: list[str] = []

    allowed_hosts = list(getattr(settings, "ALLOWED_HOSTS", None) or [])
    if getattr(settings, "USE_X_FORWARDED_HOST", False) and "*" in allowed_hosts:
        failures.append(
            "USE_X_FORWARDED_HOST=True with wildcard ALLOWED_HOSTS allows Host header injection."
        )

    proxy_header = getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
    if proxy_header is None:
        warnings.append(
            "SECURE_PROXY_SSL_HEADER is not set. Behind a reverse proxy (Nginx/Caddy/ALB), set "
            "SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https') and pass "
            "Upgrade / Connection / X-Forwarded-Proto headers for WebSockets."
        )
    elif (
        not isinstance(proxy_header, (tuple, list))
        or len(proxy_header) != 2
        or not isinstance(proxy_header[0], str)
        or not proxy_header[0].startswith("HTTP_")
        or not isinstance(proxy_header[1], str)
        or not proxy_header[1]
    ):
        failures.append(
            "SECURE_PROXY_SSL_HEADER=%r is malformed (expected e.g. ('HTTP_X_FORWARDED_PROTO', 'https'))."
            % (proxy_header,)
        )

    asgi_path = getattr(settings, "ASGI_APPLICATION", None)
    if asgi_path and not _is_http_only_mode():
        try:
            from django.utils.module_loading import import_string
            from djust.routing import DjustOriginValidator

            app = import_string(asgi_path)
            ws_app = getattr(app, "application_mapping", {}).get("websocket")
            if ws_app is not None and not isinstance(ws_app, DjustOriginValidator):
                # Walk simple middleware wrappers if any
                cursor = ws_app
                found = False
                for _ in range(8):
                    if isinstance(cursor, DjustOriginValidator):
                        found = True
                        break
                    cursor = getattr(cursor, "application", getattr(cursor, "inner", None))
                    if cursor is None:
                        break
                if not found:
                    failures.append(
                        "ASGI websocket router is not wrapped in djust.routing.DjustOriginValidator (CSWSH risk)."
                    )
        except Exception:
            pass  # Unimportable ASGI app is handled elsewhere

    if failures:
        return _CheckResult(
            "prod_proxy_headers",
            "production",
            _CheckResult.FAIL,
            "Proxy / WebSocket security headers have %d error(s)" % len(failures),
            detail="\n".join(failures + warnings),
        )
    if warnings:
        return _CheckResult(
            "prod_proxy_headers",
            "production",
            _CheckResult.WARN,
            "Proxy header configuration has %d warning(s)" % len(warnings),
            detail="\n".join(warnings),
        )
    return _CheckResult(
        "prod_proxy_headers",
        "production",
        _CheckResult.OK,
        "Proxy SSL and WebSocket origin headers configured",
    )


def _csp_has_unsafe_eval(policy: Any) -> bool:
    """Return True if a dict/mapping CSP policy includes 'unsafe-eval'."""
    if not isinstance(policy, dict):
        return False
    directives = policy.get("DIRECTIVES", policy)
    if not isinstance(directives, dict):
        return False
    for values in directives.values():
        if isinstance(values, str) and "unsafe-eval" in values:
            return True
        if isinstance(values, (list, tuple, set)) and any("unsafe-eval" in str(v) for v in values):
            return True
    return False


def check_prod_csp() -> "_CheckResult":
    """Audit Content-Security-Policy configuration for production deployments."""
    from django.conf import settings

    middleware = [str(m) for m in (getattr(settings, "MIDDLEWARE", None) or [])]
    has_csp_middleware = any("csp" in m.lower() for m in middleware)
    csp_policy = getattr(settings, "CONTENT_SECURITY_POLICY", None) or getattr(
        settings, "SECURE_CSP", None
    )
    csp_report_only = getattr(settings, "SECURE_CSP_REPORT_ONLY", None)
    legacy_csp_keys = [
        name for name in dir(settings) if name.startswith("CSP_") and getattr(settings, name, None)
    ]

    if not (has_csp_middleware or csp_policy or csp_report_only or legacy_csp_keys):
        connect_src = "'self'" if _is_http_only_mode() else "'self' wss:"
        return _CheckResult(
            "prod_csp",
            "production",
            _CheckResult.WARN,
            "No Content-Security-Policy configured",
            detail=(
                "Configure Django 6.0 ContentSecurityPolicyMiddleware (SECURE_CSP) or django-csp "
                "with default-src 'self'; script-src 'self'; style-src 'self'; connect-src %s"
                % connect_src
            ),
        )

    warnings: list[str] = []
    if _csp_has_unsafe_eval(csp_policy) or _csp_has_unsafe_eval(csp_report_only):
        warnings.append("CSP includes 'unsafe-eval'; djust does not require unsafe-eval.")
    if csp_report_only and not (csp_policy or legacy_csp_keys):
        warnings.append(
            "Only SECURE_CSP_REPORT_ONLY is configured (report-only mode, not enforcing)."
        )

    if warnings:
        return _CheckResult(
            "prod_csp",
            "production",
            _CheckResult.WARN,
            "Content-Security-Policy configured with %d warning(s)" % len(warnings),
            detail="\n".join(warnings),
        )
    return _CheckResult(
        "prod_csp",
        "production",
        _CheckResult.OK,
        "Content-Security-Policy configured",
    )


def check_prod_session_engine() -> "_CheckResult":
    """Audit SESSION_ENGINE compatibility with server-side LiveView state and cookie flags."""
    from django.conf import settings

    from djust._internal.exposure.sessions import (
        SUPPORTED_SESSION_ENGINES,
        session_engine_store,
        session_store_supported,
    )

    engine = getattr(settings, "SESSION_ENGINE", "django.contrib.sessions.backends.db")
    failures: list[str] = []
    warnings: list[str] = []

    store_cls = session_engine_store(engine)
    if store_cls is None:
        failures.append("SESSION_ENGINE=%r could not be imported." % (engine,))
    elif not session_store_supported(store_cls):
        failures.append(
            "SESSION_ENGINE=%r cannot store server-side LiveView state (persist='server' / HTTP fallback). "
            "Use one of: %s." % (engine, ", ".join(SUPPORTED_SESSION_ENGINES))
        )
    elif engine in (
        "django.contrib.sessions.backends.cache",
        "django.contrib.sessions.backends.cached_db",
    ):
        alias = getattr(settings, "SESSION_CACHE_ALIAS", "default")
        cache_cfg = (getattr(settings, "CACHES", None) or {}).get(alias, {})
        cache_backend = str(cache_cfg.get("BACKEND", "") or "")
        if "DummyCache" in cache_backend:
            failures.append(
                "SESSION_ENGINE=%r uses DummyCache (%r), which discards all session state."
                % (engine, alias)
            )
        elif "LocMemCache" in cache_backend:
            warnings.append(
                "SESSION_ENGINE=%r uses LocMemCache (%r), which is not shared across multiple "
                "Gunicorn/Uvicorn workers. Use Redis or database sessions." % (engine, alias)
            )

    if not getattr(settings, "SESSION_COOKIE_SECURE", False):
        warnings.append("SESSION_COOKIE_SECURE is False (enable for HTTPS production deployments).")
    if not getattr(settings, "SESSION_COOKIE_HTTPONLY", True):
        warnings.append("SESSION_COOKIE_HTTPONLY is False (recommended: True).")

    if failures:
        return _CheckResult(
            "prod_session_engine",
            "production",
            _CheckResult.FAIL,
            "Session engine incompatible with production LiveView state",
            detail="\n".join(failures + warnings),
        )
    if warnings:
        return _CheckResult(
            "prod_session_engine",
            "production",
            _CheckResult.WARN,
            "Session engine (%s) has %d warning(s)" % (engine.rsplit(".", 1)[-1], len(warnings)),
            detail="\n".join(warnings),
        )
    return _CheckResult(
        "prod_session_engine",
        "production",
        _CheckResult.OK,
        "Session engine OK (%s, secure cookies enabled)" % engine.rsplit(".", 1)[-1],
    )


def check_prod_tasks_worker() -> "_CheckResult":
    """Audit Django Tasks backend and db_worker readiness for @live_task background jobs."""
    from django.conf import settings
    from django.utils.module_loading import import_string

    tasks_cfg = getattr(settings, "TASKS", None)
    default_task = tasks_cfg.get("default", {}) if isinstance(tasks_cfg, dict) else {}
    backend = str(default_task.get("BACKEND", "") or "")
    installed_apps = list(getattr(settings, "INSTALLED_APPS", None) or [])

    if not backend or "ImmediateBackend" in backend or "DummyBackend" in backend:
        from djust.live_tasks import LiveTaskMixin

        has_live_task_views = bool(LiveTaskMixin.__subclasses__())
        has_db_tasks_app = any(
            app == "django_tasks_db" or app.startswith("django_tasks_db.") for app in installed_apps
        )
        if has_live_task_views or has_db_tasks_app:
            return _CheckResult(
                "prod_tasks_worker",
                "production",
                _CheckResult.WARN,
                "Django Tasks uses %s; @live_task jobs will block web requests"
                % (backend.rsplit(".", 1)[-1] if backend else "ImmediateBackend (default)"),
                detail=(
                    "Configure TASKS = {'default': {'BACKEND': 'django_tasks_db.DatabaseBackend'}} "
                    "and run `python manage.py db_worker` alongside your web server."
                ),
            )
        return _CheckResult(
            "prod_tasks_worker",
            "production",
            _CheckResult.INFO,
            "Django Tasks not configured (optional until using @live_task / LiveTaskMixin)",
            detail="Install `djust[tasks]`, add `django_tasks_db`, and run `python manage.py db_worker`.",
        )

    if "django_tasks_db" in backend:
        if not any(
            app == "django_tasks_db" or app.startswith("django_tasks_db.") for app in installed_apps
        ):
            return _CheckResult(
                "prod_tasks_worker",
                "production",
                _CheckResult.FAIL,
                "TASKS uses %s, but 'django_tasks_db' is not in INSTALLED_APPS" % backend,
                detail="Add 'django_tasks_db' to INSTALLED_APPS and run `python manage.py migrate`.",
            )

    try:
        import_string(backend)
    except Exception as exc:
        return _CheckResult(
            "prod_tasks_worker",
            "production",
            _CheckResult.FAIL,
            "TASKS backend %r could not be imported" % backend,
            detail="%s\nInstall `djust[tasks]` or verify TASKS['default']['BACKEND']." % exc,
        )

    return _CheckResult(
        "prod_tasks_worker",
        "production",
        _CheckResult.OK,
        "Django Tasks backend ready (%s)" % backend.rsplit(".", 1)[-1],
        detail="Ensure `python manage.py db_worker` (or your backend worker) runs alongside the web server.",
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

_PROD_CHECKS = [
    ("prod_djust_config", check_prod_djust_config),
    ("prod_redis", check_prod_redis),
    ("prod_origins", check_prod_origins),
    ("prod_proxy_headers", check_prod_proxy_headers),
    ("prod_csp", check_prod_csp),
    ("prod_session_engine", check_prod_session_engine),
    ("prod_tasks_worker", check_prod_tasks_worker),
]


class Command(BaseCommand):
    help = "Run djust environment health checks"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--prod",
            action="store_true",
            help=(
                "Run production readiness audit (DJUST_CONFIG, Redis, origins, "
                "proxy WS headers, CSP, session engine, Django Tasks worker)"
            ),
        )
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
            help="Run a single check by name (e.g., --check redis or --check prod_csp)",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Include timing and extra detail",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        use_prod = options.get("prod", False)
        use_json = options["json"]
        quiet = options["quiet"]
        single = options.get("check")
        verbose = options.get("verbose", False)

        # When --check names a prod_* check directly, allow running it even without --prod.
        all_registered = list(_ALL_CHECKS) + list(_PROD_CHECKS)
        if single:
            active_checks = [(n, fn) for n, fn in all_registered if n == single]
        elif use_prod:
            active_checks = all_registered
        else:
            active_checks = list(_ALL_CHECKS)

        results = []
        for _name, fn in active_checks:
            result = _timed(fn)
            if result is not None:
                results.append(result)

        if single and not results:
            # Unknown check name
            known = [n for n, _ in all_registered]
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
            self._pretty_output(results, verbose, prod=use_prod)

        # Set exit code
        if has_fail:
            raise SystemExit(2)
        if has_warn:
            raise SystemExit(1)

    def _pretty_output(
        self, results: list["_CheckResult"], verbose: bool, *, prod: bool = False
    ) -> None:
        heading = "djust doctor --prod" if prod else "djust doctor"
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(heading))
        self.stdout.write(self.style.MIGRATE_HEADING("=" * len(heading)))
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
