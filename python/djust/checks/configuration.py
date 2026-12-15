"""djust system checks — configuration checks (C0xx) — settings/CSS/ASGI validation.

Split from the former monolithic ``checks.py`` (#1822). No behavior change.
"""

from djust._framework_code import is_djust_module
import inspect
import logging
import os
import weakref
from importlib import import_module
from typing import Any, Callable, Optional

from django.core.checks import CheckMessage, register

import djust.checks as _root
from djust.checks.utils import (
    DjustError,
    DjustInfo,
    DjustWarning,
    _blank_template_comments,
    _is_check_suppressed,
    _is_framework_internal_class,
    _is_production,
    _walk_subclasses,
    _get_template_dirs,
)

logger = logging.getLogger(__name__)


def _has_asgi_server() -> bool:
    """Return True if a recognized ASGI server is importable.

    djust's README + ``djust-start`` canonical example use ``uvicorn``;
    ``daphne`` is the Channels default; ``hypercorn`` is the third common
    choice. C003 only fires when *none* is installed — telling a
    uvicorn-based project to ``pip install daphne`` is incorrect guidance
    (see #1630).

    Probed via ``importlib.util.find_spec`` (no actual import) so a
    detection failure can't ImportError-break ``manage.py check``.
    """
    import importlib.util

    for name in ("daphne", "uvicorn", "hypercorn"):
        try:
            if importlib.util.find_spec(name) is not None:
                return True
        except (ImportError, ValueError):
            continue
    return False


def _has_multiple_permission_groups(settings: Any) -> bool:
    """Return True if the project appears to use a role/group-based auth model.

    Detects one of:
      * ``django.contrib.auth.models.Group`` table has more than one row (runtime signal).
      * A known role-management package is in ``INSTALLED_APPS``
        (``rolepermissions``, ``rules``, ``django_guardian``, ``django_rules``).

    Used by check ``djust.A020`` (#659) to decide whether a hardcoded
    ``LOGIN_REDIRECT_URL`` deserves a warning about per-role redirects.

    Returns False on any exception (DB not ready, etc.) — checks must never
    raise from this helper.
    """
    installed = set(getattr(settings, "INSTALLED_APPS", []) or [])
    ROLE_PACKAGES = {
        "rolepermissions",
        "rules",
        "guardian",
        "django_guardian",
        "django_rules",
    }
    if installed & ROLE_PACKAGES:
        return True

    # Runtime signal — query the Group table if Django is ready. Guarded
    # because checks run during startup and the DB may not be initialised.
    try:
        from django.contrib.auth.models import Group

        return bool(Group.objects.count() > 1)
    except Exception:
        return False


def _check_tailwind_cdn_in_production(errors: list[CheckMessage]) -> None:
    """Check for Tailwind CDN usage in production (performance issue)."""
    template_dirs = _get_template_dirs()
    for template_dir in template_dirs:
        for root, dirs, files in os.walk(template_dir):
            for filename in files:
                if filename.endswith((".html", ".htm")):
                    # Check base/layout templates (most common location)
                    if "base" in filename.lower() or "layout" in filename.lower():
                        filepath = os.path.join(root, filename)
                        try:
                            with open(filepath, "r", encoding="utf-8") as f:
                                # A mention inside a comment loads nothing.
                                content = _blank_template_comments(f.read())
                                # Scan template content for CDN reference (not URL validation)
                                # nosemgrep: python.lang.security.audit.dangerous-system-call.dangerous-system-call
                                cdn_domain = "cdn.tailwindcss.com"
                                if cdn_domain in content:
                                    errors.append(
                                        DjustWarning(
                                            f"Tailwind CDN detected in production template: {filename}",
                                            hint=(
                                                "Using Tailwind CDN in production is slow and triggers console warnings. "
                                                "Compile Tailwind CSS instead:\n"
                                                "1. Run: python manage.py djust_setup_css tailwind\n"
                                                "2. Or manually: tailwindcss -i static/css/input.css -o static/css/output.css --minify"
                                            ),
                                            id="djust.C010",
                                        )
                                    )
                        except Exception:
                            # Silently skip templates that can't be read (permissions, encoding, etc.)
                            # This is acceptable because check failures shouldn't block startup
                            pass


def _output_css_looks_built(path: str) -> bool:
    """Return True if ``path`` looks like a real compiled Tailwind output.

    #1003 — `os.path.exists()` is insufficient: a committed placeholder
    `output.css` (e.g. ``/* Run tailwindcss ... */``) passes that test
    but the site renders without any Tailwind utilities. This helper
    extends the contract to "the file exists AND looks built":

    - **Size threshold**: real Tailwind v4 output is always > 10 KB
      (even a tiny project pulls in the preflight reset + utility set).
    - **Header marker**: the Tailwind v4 minifier emits a
      ``/*! tailwindcss ... */`` banner; bare-bones theme CSS or
      stand-alone hand-written stylesheets contain ``@layer`` blocks.
      Either marker in the first 512 bytes is sufficient.

    Both checks must pass — a 50 KB hand-rolled stylesheet without
    Tailwind markers is also "not built Tailwind output". A real
    placeholder fails both.

    Returns False on any I/O error (missing file, permission denied,
    invalid encoding) — the safest behavior is to treat the missing
    signal as "not built" and let C011 fire.
    """
    try:
        if not os.path.exists(path):
            return False
        size = os.path.getsize(path)
        if size <= 10_000:
            return False
        with open(path, "rb") as f:
            head = f.read(512).decode("utf-8", errors="replace")
    except OSError:
        return False
    return "tailwindcss" in head.lower() or "@layer" in head


def _check_missing_compiled_css(errors: list[CheckMessage]) -> None:
    """Warn if Tailwind is configured but compiled CSS is missing or stale."""
    from django.conf import settings

    # Check common Tailwind indicators
    has_tailwind_config = os.path.exists("tailwind.config.js")
    has_input_css = False

    # Check for input.css in STATICFILES_DIRS
    # Django accepts a `(prefix, path)` tuple in place of a plain path.
    static_dirs = [
        entry[1] if isinstance(entry, (list, tuple)) else entry
        for entry in getattr(settings, "STATICFILES_DIRS", [])
    ]
    for static_dir in static_dirs:
        if os.path.exists(os.path.join(static_dir, "css", "input.css")):
            has_input_css = True
            # Check if it's a Tailwind file
            try:
                with open(os.path.join(static_dir, "css", "input.css"), "r") as f:
                    content = f.read()
                    if "@import" in content and "tailwind" in content.lower():
                        has_input_css = True
                        break
            except Exception:
                # Silently skip files that can't be read (permissions, encoding, missing files)
                # This is acceptable because we're checking for Tailwind presence, not enforcement
                pass

    if has_tailwind_config or has_input_css:
        # #1003 — a committed-but-stale placeholder `output.css` (e.g.
        # `/* Run tailwindcss ... */`) silently passes a bare
        # `os.path.exists()` test, leading to a broken site that
        # serves with no Tailwind utilities and no `manage.py check`
        # warning. Use the content-sniffing helper instead so a
        # placeholder is treated the same as a missing file.
        output_built = False
        for static_dir in static_dirs:
            if _output_css_looks_built(os.path.join(static_dir, "css", "output.css")):
                output_built = True
                break

        if not output_built:
            if settings.DEBUG:
                errors.append(
                    DjustInfo(
                        "Tailwind CSS configured but output.css is missing or stale (development mode).",
                        hint=(
                            "A placeholder or empty output.css triggers this — run a "
                            "real Tailwind build for production-grade output:\n"
                            "  python manage.py djust_setup_css tailwind --watch"
                        ),
                        id="djust.C011",
                    )
                )
            else:
                errors.append(
                    DjustWarning(
                        "Tailwind CSS configured but output.css is missing or stale.",
                        hint=(
                            "A committed placeholder or empty output.css produces a site "
                            "that serves with no Tailwind utilities applied. Run:\n"
                            "  tailwindcss -i static/css/input.css -o static/css/output.css --minify\n"
                            "Or: python manage.py djust_setup_css tailwind"
                        ),
                        id="djust.C011",
                    )
                )


def _check_stale_collected_client(errors: list[CheckMessage]) -> None:
    """C013 — STATIC_ROOT/djust/client.min.js is older than the wheel-bundled
    copy at python/djust/static/djust/client.min.js (closes #1088).

    The trap: anyone with STATIC_ROOT configured (typical production setup
    behind WhiteNoise / nginx / a CDN) can ship a stale client.min.js after
    a djust wheel upgrade if they forget `collectstatic --clear`. The
    server runs new code; the browser loads old client.js → wire-protocol
    skew → mysterious VDOM patch failures. #1081 was reopened twice
    before the reporter root-caused this.

    Honors DJUST_CONFIG['suppress_checks'] = ['C013'] for users who
    deliberately serve client.min.js from elsewhere (CDN, custom build).
    """
    import hashlib
    from pathlib import Path

    from django.conf import settings

    if _is_check_suppressed("djust.C013"):
        return

    static_root = getattr(settings, "STATIC_ROOT", None)
    if not static_root:
        # No STATIC_ROOT means collectstatic isn't part of the deploy story
        return

    collected = Path(static_root) / "djust" / "client.min.js"
    if not collected.exists():
        # Either collectstatic hasn't run or the user serves client.min.js
        # from a different path. Either way, not our problem to flag here —
        # C011 (missing compiled CSS) and C012 (manual client.js) cover the
        # related symptoms.
        return

    # Find the wheel-bundled copy. djust.__file__ resolves to the installed
    # package path; static/djust/client.min.js is right alongside.
    try:
        from djust import __file__ as djust_init_path
    except ImportError:
        return
    wheel_bundled = Path(djust_init_path).parent / "static" / "djust" / "client.min.js"
    if not wheel_bundled.exists():
        return

    # Compare by content hash — mtime is unreliable across pip-install,
    # tar extraction, file-system mounts.
    def _sha256(p: Path) -> str:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        if _sha256(collected) == _sha256(wheel_bundled):
            return  # Up-to-date — quiet
    except OSError:
        return  # Permission / IO error — don't fail the check at startup

    errors.append(
        DjustWarning(
            f"Stale collectstatic copy of client.min.js detected at "
            f"{collected}. The wheel-bundled copy is different — your browser "
            f"will load outdated client code.",
            hint=(
                "Run `python manage.py collectstatic --clear --noinput` to refresh, "
                "then hard-reload the browser (Cmd+Shift+R / Ctrl+Shift+R). "
                "Suppress this check with DJUST_CONFIG = {'suppress_checks': ['C013']} "
                "if you serve client.min.js from a CDN or custom build."
            ),
            id="djust.C013",
            fix_hint=("Run: python manage.py collectstatic --clear --noinput"),
        )
    )


def _check_manual_client_js(errors: list[CheckMessage]) -> None:
    """Detect manual client.js loading in base templates (causes double-loading)."""
    template_dirs = _get_template_dirs()
    for template_dir in template_dirs:
        for root, dirs, files in os.walk(template_dir):
            for filename in files:
                if filename.endswith((".html", ".htm")):
                    # Check base/layout templates
                    if "base" in filename.lower() or "layout" in filename.lower():
                        filepath = os.path.join(root, filename)
                        try:
                            with open(filepath, "r", encoding="utf-8") as f:
                                lines = _blank_template_comments(f.read()).split("\n")
                                for line_num, line in enumerate(lines, 1):
                                    # Look for manual client.js or client.min.js loading
                                    has_manual_ref = (
                                        "djust/client.js" in line or "djust/client.min.js" in line
                                    )
                                    if has_manual_ref and "<script" in line:
                                        # Make sure it's not a comment
                                        stripped = line.strip()
                                        if not stripped.startswith(
                                            "<!--"
                                        ) and not stripped.startswith("*"):
                                            errors.append(
                                                DjustWarning(
                                                    f"Manual client.js detected in {filename}:{line_num}",
                                                    hint=(
                                                        "djust automatically injects client.js for LiveView pages. "
                                                        "Remove the manual <script src=\"{% static 'djust/client.js' %}\"> tag "
                                                        "to avoid double-loading and race conditions."
                                                    ),
                                                    id="djust.C012",
                                                    file_path=filepath,
                                                    line_number=line_num,
                                                )
                                            )
                        except Exception:
                            pass  # Skip files that can't be read


def _check_multi_tenant_asgi_set_calls(errors: list[CheckMessage]) -> None:
    """C014 — django-tenants + ASGI without TENANT_LIMIT_SET_CALLS (closes #1556).

    Under ASGI + django-tenants, every WS event handler runs through
    TenantMainMiddleware → set_tenant() → SET search_path. LiveView amplifies
    this: tick_interval polling, push_to_view re-mounts, and @notify_on_save
    re-mounts each re-enter the middleware. Without TENANT_LIMIT_SET_CALLS,
    every re-entry emits a Postgres roundtrip. Production replicas can
    exhaust the Postgres pool and serve 503 simultaneously (#1556 captured
    via py-spy on djustlive prod: ThreadPoolExecutor-1168_0, -1199_0,
    -1206_0 each holding a fresh connection).

    Fires when ALL of the following hold:
    - django-tenants is configured (django_tenants in INSTALLED_APPS OR
      TENANT_MODEL setting is set)
    - ASGI_APPLICATION is set (the deployment is ASGI-shaped)
    - TENANT_LIMIT_SET_CALLS is unset or False

    Suppress with DJUST_CONFIG = {'suppress_checks': ['C014']} if the app
    deliberately tolerates the per-request SET search_path cost (e.g., low
    concurrency, no LiveView polling, or a hardened pgbouncer in front).

    Tracking #1557 for the framework-level fix (per-WS-session tenant cache).
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C014"):
        return

    installed = list(getattr(settings, "INSTALLED_APPS", []))
    has_tenants_app = "django_tenants" in installed
    has_tenant_model = getattr(settings, "TENANT_MODEL", None) is not None
    if not (has_tenants_app or has_tenant_model):
        return

    if not getattr(settings, "ASGI_APPLICATION", None):
        return

    if getattr(settings, "TENANT_LIMIT_SET_CALLS", False):
        return

    errors.append(
        DjustWarning(
            "django-tenants integration is deprecated under djust — and "
            "this deploy is missing TENANT_LIMIT_SET_CALLS, which means "
            "every WS event will emit a redundant `SET search_path` and "
            "can exhaust the Postgres connection pool under LiveView load.",
            hint=(
                "django-tenants (schema-per-tenant) is DEPRECATED as a "
                "multi-tenancy strategy for djust applications. djust "
                "ships its own built-in row-level multi-tenancy "
                "(`djust.tenants`) which is the recommended and default "
                "ASGI-native path — it has no `SET search_path` in the "
                "per-event path by construction, so the connection-storm "
                "class of bug that motivated this check (#1556) does not "
                "exist on that path. Migrate to `djust.tenants` — see "
                "docs/website/guides/multi-tenant.md "
                "(`Choosing Your Multi-Tenancy Strategy`) for the "
                "decision criteria and migration target, and "
                "docs/website/guides/migrating-from-django-tenants.md "
                "for the step-by-step migration recipe (data migration, "
                "code/settings diffs, rollout, isolation canary). "
                "If you cannot migrate immediately, the stopgap is to "
                "set `TENANT_LIMIT_SET_CALLS = True` in settings; this "
                "django-tenants flag skips the `SET search_path` wire "
                "trip when the connection is already on the right "
                "tenant, which prevents the per-event Postgres roundtrip "
                "but does NOT make django-tenants supported long-term. "
                "See #1556 for the prod incident that motivated this "
                "check, and #1557 for the tracked framework-level fix "
                "for the migration period (per-WS-session tenant cache). "
                "Suppress with DJUST_CONFIG = {'suppress_checks': ['C014']}."
            ),
            id="djust.C014",
            fix_hint=(
                "Recommended: migrate to djust.tenants (row-level "
                "multi-tenancy) — see docs/website/guides/multi-tenant.md "
                "for the strategy decision and "
                "docs/website/guides/migrating-from-django-tenants.md "
                "for the step-by-step migration recipe. "
                "django-tenants integration is deprecated under djust. "
                "Stopgap until migration: add `TENANT_LIMIT_SET_CALLS = "
                "True` to your Django settings file. Under the stopgap "
                "also size Postgres `max_connections` for "
                "`replicas × ASGI_THREAD_LIMIT` and consider a "
                "transaction-pooling pgbouncer in front for any "
                "multi-replica multi-tenant deploy."
            ),
        )
    )


def _check_tenant_strict_mode_disabled(errors: list[CheckMessage]) -> None:
    """S006 — DJUST_TENANTS['STRICT_MODE'] explicitly False (fail-open tenancy).

    Finding #6 (CWE-862/CWE-636). djust's tenant-scoped managers
    (``TenantManager`` / ``TenantQuerySet.as_manager``) fail CLOSED by default:
    when no tenant is bound to the current context they return ``.none()`` so a
    missing tenant can never leak another tenant's rows. Setting
    ``DJUST_TENANTS['STRICT_MODE'] = False`` flips this to fail-OPEN — a query
    with no tenant bound returns ALL tenants' rows.

    This is especially dangerous on the live (WebSocket/SSE) path: the tenant is
    bound from the resolved view tenant, but any code path that queries a
    tenant-scoped model WITHOUT a tenant in context (a bug, an un-resolved
    tenant, a background task) discloses every tenant's data instead of erroring
    closed. Warn so the operator confirms the opt-out is intentional.

    Suppress with DJUST_CONFIG = {'suppress_checks': ['S006']} (or 'djust.S006').
    """
    from django.conf import settings

    if _is_check_suppressed("djust.S006"):
        return

    djust_tenants = getattr(settings, "DJUST_TENANTS", {}) or {}
    # Only fire when STRICT_MODE is *explicitly* set to a falsy value — absence
    # means the safe default (fail-closed) is in effect.
    if "STRICT_MODE" not in djust_tenants:
        return
    if djust_tenants.get("STRICT_MODE"):
        return

    errors.append(
        DjustWarning(
            "DJUST_TENANTS['STRICT_MODE'] is set to False — djust tenant "
            "isolation is fail-OPEN. Tenant-scoped queries that run without a "
            "tenant bound to the current context will return EVERY tenant's "
            "rows instead of an empty set, risking cross-tenant data "
            "disclosure (especially on the WebSocket/SSE live path).",
            hint=(
                "Remove DJUST_TENANTS['STRICT_MODE'] (or set it to True) to "
                "keep fail-closed isolation: with no tenant in context, "
                "tenant-scoped managers return .none(). STRICT_MODE=False is a "
                "backwards-compat escape hatch only — if you rely on it, scope "
                "every query explicitly (Model.objects.unscoped(reason=...) for "
                "deliberate cross-tenant reads) and ensure the tenant is always "
                "resolved on the live path. Suppress with "
                "DJUST_CONFIG = {'suppress_checks': ['S006']} if the fail-open "
                "behaviour is genuinely intended."
            ),
            id="djust.S006",
            fix_hint=(
                "In your Django settings, remove the "
                "`DJUST_TENANTS['STRICT_MODE'] = False` line (the default is "
                "True / fail-closed), or set it to True. Only keep it False if "
                "you have audited every tenant-scoped query for an explicit "
                "tenant filter."
            ),
        )
    )


def _check_server_state_max_age(errors: list[CheckMessage]) -> None:
    """C020 — DJUST_SERVER_STATE_MAX_AGE must be an int from 1 to 86400 seconds.

    ADR-038 explicit server-state envelopes use it as their restore lifetime. An
    invalid value makes every explicit persistence adapter fail closed at
    runtime, so report it at startup instead. Absent means the 3600 s default.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C020"):
        return
    if not hasattr(settings, "DJUST_SERVER_STATE_MAX_AGE"):
        return
    value = settings.DJUST_SERVER_STATE_MAX_AGE
    if type(value) is int and 0 < value <= 86400:
        return
    errors.append(
        DjustError(
            "DJUST_SERVER_STATE_MAX_AGE must be an integer number of seconds from 1 to 86400.",
            hint=(
                "It bounds how long an explicit server-state envelope can be restored. "
                "With an invalid value, explicit views cannot load or save server "
                "state. Remove the setting to use the default of 3600."
            ),
            id="djust.C020",
            fix_hint="Set `DJUST_SERVER_STATE_MAX_AGE = 3600` (or remove it) in your settings.",
        )
    )


def _check_explicit_state_save_timeout(errors: list[CheckMessage]) -> None:
    """C024 — DJUST_EXPLICIT_STATE_SAVE_TIMEOUT must be seconds in (0, 10].

    It bounds how long an ADR-038 explicit turn waits for its state save,
    counted from when the save starts running (#3200). At runtime an invalid
    value falls back to the 2 s default (#4098), so report it at startup
    instead of letting the configured value be silently ignored.
    """
    from django.conf import settings

    from .._exposure_sessions import valid_explicit_state_save_timeout

    if _is_check_suppressed("djust.C024"):
        return
    if not hasattr(settings, "DJUST_EXPLICIT_STATE_SAVE_TIMEOUT"):
        return
    if valid_explicit_state_save_timeout(settings.DJUST_EXPLICIT_STATE_SAVE_TIMEOUT):
        return
    errors.append(
        DjustError(
            "DJUST_EXPLICIT_STATE_SAVE_TIMEOUT must be a number of seconds greater than 0 "
            "and at most 10.",
            hint=(
                "It bounds how long an explicit view's turn waits for its state save. "
                "With an invalid value the runtime uses the default of 2 seconds."
            ),
            id="djust.C024",
            fix_hint="Set `DJUST_EXPLICIT_STATE_SAVE_TIMEOUT = 0.5` (or remove it) in your settings.",
        )
    )


def _check_worker_threads(errors: list[CheckMessage]) -> None:
    """C021 — ``LIVEVIEW_CONFIG['worker_threads']`` must be a documented value.

    ``None`` / ``False`` / ``0`` (stock), ``True`` / ``"auto"`` (one thread per
    CPU) or an ``int`` thread count (#3074). Anything else is treated as "off"
    at runtime, so a typo would silently keep the single shared thread.
    ``LIVEVIEW_CONFIG['worker_pinning']`` must be ``True`` or ``False``.
    """
    from ..config import config
    from ..worker_pool import resolve_pool_size

    if _is_check_suppressed("djust.C021"):
        return
    try:
        resolve_pool_size(config.get("worker_threads", None))
    except ValueError as exc:
        errors.append(
            DjustError(
                str(exc),
                hint=(
                    "worker_threads pins each WebSocket session to one thread of a pool. "
                    "With an invalid value djust keeps the default: one thread shared by "
                    "every session."
                ),
                id="djust.C021",
                fix_hint=(
                    "Set `LIVEVIEW_CONFIG['worker_threads']` to `True` (one thread per CPU), "
                    "an integer thread count, or remove it."
                ),
            )
        )
    pinning = config.get("worker_pinning", True)
    if pinning is not True and pinning is not False:
        errors.append(
            DjustError(
                "LIVEVIEW_CONFIG['worker_pinning'] must be True or False; got %s"
                % repr(pinning)[:80],
                hint=(
                    "worker_pinning=False gives each WebSocket session a lane of the "
                    "worker pool instead of a thread of its own. With an invalid value "
                    "djust keeps the default: each session pinned to one thread."
                ),
                id="djust.C021",
                fix_hint="Set `LIVEVIEW_CONFIG['worker_pinning']` to `True` or `False`, or remove it.",
            )
        )


def _check_unsupplied_names_mode(errors: list[CheckMessage]) -> None:
    """C043 -- ``DJUST_UNSUPPLIED_NAMES`` must be "debug", "warn" or "error" (#4279).

    The render path falls back to "debug" on a bad value (and logs once), so a typo
    would silently turn the strictness off; this makes it fail at startup.
    """
    from django.conf import settings

    from djust._exposure_unsupplied import SETTING, _normalised_mode, invalid_mode_message

    if _is_check_suppressed("djust.C043"):
        return
    if not hasattr(settings, SETTING):
        return
    value = getattr(settings, SETTING)
    if _normalised_mode(value) is None:
        errors.append(
            DjustError(
                invalid_mode_message(value),
                hint=(
                    "An invalid value is ignored at render time (it behaves as "
                    '"debug"), so the strictness you meant to set is off.'
                ),
                id="djust.C043",
                fix_hint='Set `DJUST_UNSUPPLIED_NAMES` to `"debug"`, `"warn"` or `"error"`.',
            )
        )


def _check_childless_inclusion_tags(errors: list[CheckMessage]) -> None:
    """C044 -- an ``inclusion_tag`` in a childless library (#4302).

    Childless means ``register.djust_childless = True`` or a name in
    ``LIVEVIEW_CONFIG['childless_tag_libraries']``.

    The page-shell scan reads the page's own templates, not the template an
    inclusion tag renders, so a ``{% live_render %}`` there would not be seen.
    DEBUG only: it resolves every installed tag library.
    """
    from django.conf import settings

    if not settings.DEBUG or _is_check_suppressed("djust.C044"):
        return
    try:
        from djust import template_libraries

        from djust.runtime import _project_childless_libraries

        vouched = set(_project_childless_libraries())
        names = sorted({*template_libraries._library_map(), *vouched})
    except Exception:  # noqa: BLE001 — a broken library map is not this check's job
        return
    for name in names:
        try:
            found = template_libraries._find_library(name)
        except Exception:  # noqa: BLE001 — an unloadable library is not this check's job
            continue
        if name not in vouched and getattr(found, "djust_childless", False) is not True:
            continue
        tags = getattr(found, "tags", None)
        if not isinstance(tags, dict):
            continue
        for tag, fn in sorted(tags.items()):
            if "InclusionNode" not in getattr(getattr(fn, "__code__", None), "co_names", ()):
                continue
            errors.append(
                DjustWarning(
                    "Tag library %r is childless but %r is an inclusion tag." % (name, tag),
                    hint=(
                        "The page-shell scan does not follow inclusion templates, so a "
                        "{%% live_render %%} in the template of {%% %s %%} would not be "
                        "registered. Drop the marker, or make sure the inclusion template "
                        "never mounts a child view." % tag
                    ),
                    id="djust.C044",
                    fix_hint=(
                        "Drop `%s` from the childless marker or setting, or keep "
                        "`{%% live_render %%}` out of the template `%s` renders." % (name, tag)
                    ),
                )
            )


def _check_ws_path(errors: list[CheckMessage]) -> None:
    """C025 — ``DJUST_WS_PATH`` must be a path starting with a single ``/`` (#3186).

    ``{% djust_client_config %}`` emits the setting verbatim as the WebSocket
    path. The client honors only a root-relative path (so the socket always
    targets the page's own host); any other value is ignored with a browser
    ``console.warn`` and the socket goes to ``/ws/live/``, which is not what
    the operator asked for.
    """
    from django.conf import settings

    from ..templatetags.live_tags import ws_path_is_valid

    if _is_check_suppressed("djust.C025"):
        return
    value = getattr(settings, "DJUST_WS_PATH", None)
    if isinstance(value, str):
        value = value.strip()  # the client trims the emitted value
    # Falsy is unset, as in {% djust_client_config %} (``if pinned:``).
    if not value or ws_path_is_valid(value):
        return
    errors.append(
        DjustError(
            "DJUST_WS_PATH is %s; it must be a path starting with a single '/'." % repr(value)[:80],
            hint=(
                "The client ignores any other value (an absolute URL, '//host/...', a "
                "relative path) and connects to '/ws/live/' instead, so the socket never "
                "uses the path you set."
            ),
            id="djust.C025",
            fix_hint="Set `DJUST_WS_PATH` to a path such as `'/ws/live/'`, or remove it.",
        )
    )


def _check_http_fallback_background_timeout(errors: list[CheckMessage]) -> None:
    """C028 — ``LIVEVIEW_CONFIG['http_fallback_background_timeout']`` is ``None`` or a number in (0, TIMEOUT_MAX].

    Anything else (``"30"``, ``0``, ``True``, ``nan``) is read as no deadline,
    so a typo would silently leave the page-POST fallback waiting on a task that
    never returns (#3634).
    """
    from ..config import config, valid_http_fallback_background_timeout

    if _is_check_suppressed("djust.C028"):
        return
    value = config.get("http_fallback_background_timeout")
    if value is None or valid_http_fallback_background_timeout(value):
        return
    try:
        shown = repr(value)[:80]
    except ValueError:  # an int of more than 4300 digits has no repr
        shown = "an integer with too many digits to show"
    errors.append(
        DjustError(
            "LIVEVIEW_CONFIG['http_fallback_background_timeout'] is %s; it must be None or a "
            "number of seconds greater than 0 and at most threading.TIMEOUT_MAX "
            "(about 9.2e9)." % shown,
            hint=(
                "With any other value djust applies no deadline: a start_async task that does "
                "not return holds the HTTP fallback POST open for as long as it runs. A value "
                "above threading.TIMEOUT_MAX (the longest a thread can wait) is rejected, not "
                "clamped."
            ),
            id="djust.C028",
            fix_hint=(
                "Set `LIVEVIEW_CONFIG['http_fallback_background_timeout']` to a number of "
                "seconds such as `30`, or remove it."
            ),
        )
    )


def _check_query_budget_mode(errors: list[CheckMessage]) -> None:
    """C029 — ``LIVEVIEW_CONFIG['query_budget']`` is ``None``, ``"off"``, ``"warn"`` or ``"error"``.

    Anything else (``True``, ``"WARN"``, ``1``) is read as ``"warn"`` by the
    request path, which says so once in the log; a project that wrote
    ``"query_budget": True`` meaning "on, as errors" would never learn it (#3701).
    """
    from .._query_budget import MODES, _shown, valid_mode
    from ..config import config

    if _is_check_suppressed("djust.C029"):
        return
    value = config.get("query_budget")
    if valid_mode(value):
        return
    errors.append(
        DjustError(
            "LIVEVIEW_CONFIG['query_budget'] is %s; it must be None or one of %s."
            % (_shown(value), ", ".join(repr(m) for m in MODES)),
            hint=(
                "djust reads any other value as 'warn'. 'warn' logs a phase over its "
                "view's query_budget, 'error' raises QueryBudgetExceeded, 'off' never measures."
            ),
            id="djust.C029",
            fix_hint='Set `LIVEVIEW_CONFIG[\'query_budget\']` to `"warn"`, `"error"` or `"off"`, or remove it.',
        )
    )


def _views_declaring_server_state(LiveView: type, ExposureContract: Any) -> list[str]:
    """Project LiveViews that declare a ``persist="server"`` field (C030), sorted."""
    views = []
    for cls in _walk_subclasses(LiveView):
        if _is_framework_internal_class(cls) or cls.__dict__.get("abstract") is True:
            continue
        try:
            fields = ExposureContract.from_view_class(cls).fields
        except Exception:  # noqa: BLE001 — declarations that do not compile are V-checks' report
            continue
        if any(exposure.persist == "server" for exposure in fields.values()):
            views.append("%s.%s" % (cls.__module__, cls.__qualname__))
    return sorted(set(views))


def _check_server_state_session_engine(errors: list[CheckMessage]) -> None:
    """C030 — declared ``persist="server"`` state needs a server-side session store (#4092).

    Server state is kept in the session, so a store that cannot hold it (the
    signed-cookies engine, a custom engine) fails every request of such a view.
    The runtime refuses with :class:`~djust._exposure_sessions.UnsupportedSessionEngine`;
    this reports the combination at startup. Django's server-side stores and
    their subclasses count, as at runtime (#4128).
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C030"):
        return
    try:
        from djust._exposure import ExposureContract
        from djust._exposure_sessions import (
            SUPPORTED_SESSION_ENGINES,
            session_engine_store,
            session_store_supported,
        )
        from djust.live_view import LiveView
    except ImportError:
        return  # LiveView not importable (Rust extension missing) — skip.
    engine = getattr(settings, "SESSION_ENGINE", "django.contrib.sessions.backends.db")
    # Decided by the class the engine resolves to, as the runtime decides by
    # the request's session class: an engine module that re-exports a
    # supported store, or subclasses one, is supported.
    store = session_engine_store(engine)
    if store is None or session_store_supported(store):
        return
    views = _views_declaring_server_state(LiveView, ExposureContract)
    if not views:
        return
    shown = ", ".join(views[:5]) + (" and %d more" % (len(views) - 5) if len(views) > 5 else "")
    errors.append(
        DjustError(
            'SESSION_ENGINE is %r, which cannot hold state declared with persist="server" '
            "(declared by %s)." % (engine, shown),
            hint=(
                "Server state is kept in a server-side session. Every request of these "
                "views fails while the engine cannot hold it. Supported engines: %s, "
                "and any engine whose SessionStore subclasses one of theirs."
                % ", ".join(SUPPORTED_SESSION_ENGINES)
            ),
            id="djust.C030",
            fix_hint=(
                "Set `SESSION_ENGINE` to one of the supported engines, or declare the "
                'state without `persist="server"`.'
            ),
        )
    )


def _views_saving_state(LiveView: type) -> tuple[list[str], list[str]]:
    """Project LiveViews whose state is saved between requests, and those whose
    ``automatic_state`` is not ``True``, ``False`` or ``None`` (C034 / C035)."""
    from djust import _automatic_state

    saving, invalid = [], []
    for cls in _walk_subclasses(LiveView):
        if _is_framework_internal_class(cls) or cls.__dict__.get("abstract") is True:
            continue
        name = "%s.%s" % (cls.__module__, cls.__qualname__)
        value = inspect.getattr_static(cls, _automatic_state.VIEW_ATTRIBUTE, None)
        if value is not None and type(value) is not bool:
            invalid.append(name)
            continue
        on = _automatic_state.project_saving_enabled() if value is None else value
        if on:
            saving.append(name)
    return sorted(set(saving)), sorted(set(invalid))


def _shown(names: list[str]) -> str:
    return ", ".join(names[:5]) + (" and %d more" % (len(names) - 5) if len(names) > 5 else "")


def _check_automatic_state_session_engine(errors: list[CheckMessage]) -> None:
    """C034 — view state is to be saved, and the session engine cannot hold it (#4128).

    A view's state is saved in the server-side session between requests. With
    the signed-cookies engine, or an engine built on none of Django's
    server-side stores, nothing is saved: every fallback request mounts again,
    with one log line. This says so at startup and names the two ways out.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C034"):
        return
    try:
        from djust._automatic_state import SETTING
        from djust._exposure_sessions import (
            SUPPORTED_SESSION_ENGINES,
            session_engine_store,
            session_store_supported,
        )
        from djust.live_view import LiveView
    except ImportError:
        return  # LiveView not importable (Rust extension missing) — skip.
    engine = getattr(settings, "SESSION_ENGINE", "django.contrib.sessions.backends.db")
    store = session_engine_store(engine)
    if store is None or session_store_supported(store):
        return
    saving, _invalid = _views_saving_state(LiveView)
    if not saving:
        return
    errors.append(
        DjustWarning(
            "SESSION_ENGINE is %r, which cannot hold saved view state, so nothing is saved "
            "between requests for %s." % (engine, _shown(saving)),
            hint=(
                "A view's state is saved in a server-side session. With this engine every "
                "page-POST fallback request runs mount() again and a reconnect starts from "
                "mount(). Engines that can hold it: %s, and any engine whose SessionStore "
                "subclasses one of theirs." % ", ".join(SUPPORTED_SESSION_ENGINES)
            ),
            id="djust.C034",
            fix_hint=(
                "Set `SESSION_ENGINE` to a server-side engine, or say that nothing is to be "
                "saved: `%s = False` in settings, or `automatic_state = False` on a view." % SETTING
            ),
        )
    )


def _check_automatic_state_switch(errors: list[CheckMessage]) -> None:
    """C035 — the saved-state switch holds something that is not a bool (#4128).

    ``DJUST_AUTOMATIC_STATE`` and a view's ``automatic_state`` are ``True`` or
    ``False`` (the view's may be ``None``: the project's value). Anything else
    is read as OFF, so a mistake never saves state nobody asked for; this
    reports it.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C035"):
        return
    try:
        from djust._automatic_state import SETTING, VIEW_ATTRIBUTE
        from djust.live_view import LiveView
    except ImportError:
        return
    problems = []
    value = getattr(settings, SETTING, True)
    if type(value) is not bool:
        problems.append("%s is %r" % (SETTING, value))
    _saving, invalid = _views_saving_state(LiveView)
    if invalid:
        problems.append("%s on %s" % (VIEW_ATTRIBUTE, _shown(invalid)))
    if not problems:
        return
    errors.append(
        DjustError(
            "The saved-state switch must be True or False: %s." % "; ".join(problems),
            hint=(
                "Any other value is read as off: the state of the views it covers is not "
                "saved between requests."
            ),
            id="djust.C035",
            fix_hint=(
                "Set `%s` to `True` or `False`, and a view's `%s` to `True`, `False` or "
                "`None` (the project's value)." % (SETTING, VIEW_ATTRIBUTE)
            ),
        )
    )


def _check_database_side_writes(errors: list[CheckMessage]) -> None:
    """C042 — models whose rows the database may change by itself (#4112).

    After a step of a view writes, djust re-reads what the view holds only when
    the written table is one the view read. A write the database makes by
    itself is not a statement djust sees: a model over a database view or
    another unmanaged table (``Meta.managed = False``), and a foreign key whose
    deletion the database performs (an ``on_delete`` named ``DB_*``). Info, once,
    when such models exist and ``DJUST_REFRESH_ON_ANY_WRITE`` is off.
    """
    from django.apps import apps
    from django.conf import settings

    from djust._held_rows import ANY_WRITE_SETTING

    if getattr(settings, ANY_WRITE_SETTING, False) or _is_check_suppressed("djust.C042"):
        return
    found: list[str] = []
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy:
            continue
        if not meta.managed:
            found.append("%s (managed = False)" % meta.label)
            continue
        for field in meta.get_fields():
            on_delete = getattr(getattr(field, "remote_field", None), "on_delete", None)
            action = str(getattr(on_delete, "__name__", ""))
            if action.startswith("DB_"):
                found.append("%s.%s (%s)" % (meta.label, field.name, action))
    if not found:
        return
    errors.append(
        DjustInfo(
            "The database may change rows of %s by itself; a view holding them is "
            "not refreshed by those changes." % _shown(sorted(found)),
            hint=(
                "djust re-reads what a view holds after a write to a table the view read. "
                "A database view, a trigger or a cascade done by the database changes "
                "rows no statement named."
            ),
            id="djust.C042",
            fix_hint=(
                "Set `DJUST_REFRESH_ON_ANY_WRITE = True` to re-read after every write, "
                "or call `self.rows_changed(Model)` after the write; suppress C042 if "
                "these tables only change through your own statements."
            ),
        )
    )


def _check_state_save_interval(errors: list[CheckMessage]) -> None:
    """C040 / C041 — the save interval (design: save frequency).

    C040: ``DJUST_STATE_SAVE_INTERVAL`` or a view's ``state_save_interval`` is
    not ``0`` or a number of seconds from 0.5 to 60, or exceeds half of
    ``DJUST_SERVER_STATE_MAX_AGE``. At run time such a value is read as 0
    (every turn saved before its reply), so this says so at startup.

    C041 (info): ``DJUST_STATE_STORE_STRICT`` is on and an interval is set:
    strict means a turn whose state cannot be stored is refused, a per-turn
    promise, so every turn is saved before its reply and the interval has no
    effect.
    """
    from django.conf import settings

    try:
        from djust import _save_policy
        from djust.live_view import LiveView
    except ImportError:
        return

    def problem(value: Any) -> Optional[str]:
        if value == 0 and type(value) is int:
            return None
        if not _save_policy._valid(value):
            return "%r is not 0 or a number of seconds from %s to %s" % (
                value,
                _save_policy.MIN_INTERVAL_S,
                _save_policy.MAX_INTERVAL_S,
            )
        if value != 0 and not _save_policy.within_lifetime(float(value)):
            return "%r exceeds half of DJUST_SERVER_STATE_MAX_AGE" % (value,)
        return None

    problems = []
    configured = []
    value = getattr(settings, _save_policy.SETTING, 0)
    found = problem(value)
    if found is not None:
        problems.append("%s: %s" % (_save_policy.SETTING, found))
    elif value:
        configured.append(_save_policy.SETTING)
    for cls in _walk_subclasses(LiveView):
        if _is_framework_internal_class(cls):
            continue
        own = inspect.getattr_static(cls, _save_policy.VIEW_ATTRIBUTE, None)
        if own is None:
            continue
        name = "%s.%s" % (cls.__module__, cls.__qualname__)
        found = problem(own)
        if found is not None:
            problems.append("%s.%s: %s" % (name, _save_policy.VIEW_ATTRIBUTE, found))
        elif own:
            configured.append(name)
    if problems and not _is_check_suppressed("djust.C040"):
        errors.append(
            DjustError(
                "The state save interval cannot be used: %s." % "; ".join(sorted(problems)[:5]),
                hint=(
                    "Such a value is read as 0: every turn's state is saved before its "
                    "reply, as with no interval set."
                ),
                id="djust.C040",
                fix_hint=(
                    "Set `%s` (or a view's `%s`) to 0 or a number of seconds from %s to %s, "
                    "at most half of `DJUST_SERVER_STATE_MAX_AGE`."
                    % (
                        _save_policy.SETTING,
                        _save_policy.VIEW_ATTRIBUTE,
                        _save_policy.MIN_INTERVAL_S,
                        _save_policy.MAX_INTERVAL_S,
                    )
                ),
            )
        )
    from djust import state_store

    if (
        configured
        and getattr(settings, state_store.STRICT_SETTING, False) is True
        and not _is_check_suppressed("djust.C041")
    ):
        errors.append(
            DjustInfo(
                "DJUST_STATE_STORE_STRICT is on, so the state save interval set on %s has "
                "no effect." % _shown(sorted(configured)),
                hint=(
                    "Strict refuses a turn whose state cannot be stored, which needs every "
                    "turn saved before its reply."
                ),
                id="djust.C041",
                fix_hint=(
                    "Remove the interval, or turn `DJUST_STATE_STORE_STRICT` off to let "
                    "turns be saved after their reply."
                ),
            )
        )


def _check_csp_strict_alias(errors: list[CheckMessage]) -> None:
    """C039: ``csp_strict`` and ``csp_strict_styles`` resolve to different values.

    ``csp_strict_styles`` is the name the strict-CSP switch shipped with (#3979);
    ``csp_strict`` is its name now that it also covers inline handlers (#4146). Either on
    means strict, so ``{"csp_strict": False, "csp_strict_styles": True}`` is strict: a
    project that sets both differently has said two things, and this refuses to guess. Each
    key is resolved as the config loader resolves it: ``LIVEVIEW_CONFIG`` first, then
    ``DJUST_CONFIG`` (#1993).
    """
    from django.conf import settings

    sources = []
    for setting in ("LIVEVIEW_CONFIG", "DJUST_CONFIG"):
        value = getattr(settings, setting, None)
        sources.append((setting, value if isinstance(value, dict) else {}))

    resolved = {}
    for key in ("csp_strict", "csp_strict_styles"):
        for setting, values in sources:
            if key in values:
                resolved[key] = (setting, values[key])
                break
    if len(resolved) < 2:
        return
    (strict_from, strict), (styles_from, styles) = (
        resolved["csp_strict"],
        resolved["csp_strict_styles"],
    )
    if bool(strict) == bool(styles):
        return
    if _is_check_suppressed("djust.C039"):
        return
    errors.append(
        DjustError(
            '%s sets "csp_strict" to %r and %s sets "csp_strict_styles" to %r.'
            % (strict_from, strict, styles_from, styles),
            hint=(
                '"csp_strict_styles" is the earlier name of "csp_strict", the one switch for '
                "output a strict Content-Security-Policy accepts. Either one on turns it on."
            ),
            id="djust.C039",
            fix_hint='Keep only `LIVEVIEW_CONFIG["csp_strict"]` and remove `csp_strict_styles`.',
        )
    )


def _check_state_store(errors: list[CheckMessage]) -> None:
    """C036 / C037 / C038 — the state store named in settings cannot be used (#4132).

    ``DJUST_STATE_STORE`` names where a view's saved state is kept. A path
    that does not import, or does not name a store, is C036; the built-in
    sealed store without the ``cryptography`` package or without usable keys
    is C037. Either way nothing is saved at run time (the state is never
    written to the session in the clear instead), so this says so at startup.
    """
    from django.conf import settings

    try:
        from djust import state_store
    except ImportError:
        return
    strict = getattr(settings, state_store.STRICT_SETTING, False)
    if type(strict) is not bool and not _is_check_suppressed("djust.C038"):
        # C038: only True is strict, so 1 or "true" would silently serve an
        # event whose state was not stored.
        errors.append(
            DjustError(
                "%s must be True or False, not %r."
                % (state_store.STRICT_SETTING, type(strict).__name__),
                hint=(
                    "Only True refuses an event whose state cannot be stored. Any other "
                    "value is read as not strict: such an event is served unsaved."
                ),
                id="djust.C038",
                fix_hint="Set `%s` to `True` or `False`." % state_store.STRICT_SETTING,
            )
        )
    raw = getattr(settings, state_store.SETTING, None)
    if raw is None:
        return
    try:
        store = state_store.build_store(raw)
    except state_store.StateStoreConfigurationError as error:
        if not _is_check_suppressed("djust.C036"):
            errors.append(
                DjustError(
                    "%s cannot be used: %s" % (state_store.SETTING, error),
                    hint=(
                        "Until it is fixed no view state is saved between requests: every "
                        "page-POST fallback request and reconnect starts from mount()."
                    ),
                    id="djust.C036",
                    fix_hint=(
                        "Set `%s` to the dotted path of a `djust.state_store.ViewStateStore` "
                        "subclass, for example "
                        "`djust.state_store.SealedSessionViewStateStore`, or remove it to keep "
                        "state in the session." % state_store.SETTING
                    ),
                )
            )
        return
    if not isinstance(store, state_store.SealedSessionViewStateStore):
        return
    if _is_check_suppressed("djust.C037"):
        return
    problem = None
    try:
        state_store._aesgcm()
        state_store.sealing_keys()
    except state_store.StateStoreConfigurationError as error:
        problem = str(error)
    except Exception as error:  # noqa: BLE001 — a keys callable may raise anything
        # Its message may hold key material: the type only.
        problem = "%s could not be read: its callable raised %s." % (
            state_store.KEYS_SETTING,
            type(error).__name__,
        )
    if problem is None:
        return
    errors.append(
        DjustError(
            "The sealed state store cannot seal: %s" % problem,
            hint=(
                "Until it is fixed no view state is saved between requests. djust never "
                "falls back to SECRET_KEY or to unsealed state in the session."
            ),
            id="djust.C037",
            fix_hint=(
                "Install `djust[sealed-state]` and set `%s` to a list of keys (make one with "
                "`djust.state_store.generate_key()`); the first seals, every one opens."
                % state_store.KEYS_SETTING
            ),
        )
    )


#: Django cache backends whose entries one process cannot see from another.
_PROCESS_LOCAL_CACHES = {
    "django.core.cache.backends.locmem.LocMemCache": "LocMemCache (one copy per process)",
    "django.core.cache.backends.dummy.DummyCache": "DummyCache (stores nothing)",
}


def _check_process_local_session_cache(errors: list[CheckMessage]) -> None:
    """C031 — the session store is a cache only this process can see (#4103).

    A view's state is kept in the session (every view's since #4107, declared
    ``persist="server"`` fields included). With ``SESSION_ENGINE`` ``cache``
    over ``LocMemCache`` each process holds its own sessions, so a request or a
    socket that lands on another process does not find the session; with
    ``cached_db`` another process may read its own stale copy. Reported with
    ``DEBUG`` off only (``_is_production``): a development server is one
    process, where the local cache works.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C031"):
        return
    engine = getattr(settings, "SESSION_ENGINE", "django.contrib.sessions.backends.db")
    # Decided by the store class the engine resolves to, as the runtime decides
    # (#4128): a project's subclass of the cache or cached_db store counts.
    from django.contrib.sessions.backends.cache import SessionStore as _CacheStore
    from django.contrib.sessions.backends.cached_db import SessionStore as _CachedDBStore

    from djust._exposure_sessions import session_engine_store

    store = session_engine_store(engine)
    if not isinstance(store, type) or not issubclass(store, (_CacheStore, _CachedDBStore)):
        return
    cache_only = issubclass(store, _CacheStore)
    alias = getattr(settings, "SESSION_CACHE_ALIAS", "default")
    caches = getattr(settings, "CACHES", None) or {}
    config = caches.get(alias)
    if not isinstance(config, dict):
        return
    backend = config.get("BACKEND", "")
    label = _PROCESS_LOCAL_CACHES.get(backend)
    if label is None:
        return
    # A dummy cache loses sessions with one process too, so it is reported in
    # development as well; a local cache only matters with several processes.
    if not backend.endswith(".DummyCache") and not _is_production():
        return
    if backend.endswith(".DummyCache"):
        message = (
            "SESSION_ENGINE is %r over the %r cache, which is DummyCache: it stores nothing, "
            "so %s even with one process."
            % (
                engine,
                alias,
                "every request starts a new session and the view's state is lost"
                if cache_only
                else "every session read goes to the database and the cache does nothing",
            )
        )
    else:
        effect = (
            "each process keeps its own sessions, so a request or socket served by another "
            "process mounts fresh and loses the view's state"
            if cache_only
            else "another process can read its own stale copy of the session"
        )
        message = (
            "SESSION_ENGINE is %r over the %r cache, which is %s: with more than one "
            "process, %s." % (engine, alias, label, effect)
        )
    errors.append(
        DjustWarning(
            message,
            hint=(
                "djust keeps view state in the session. Use a session store every process "
                "shares: the db or cached_db engine over a shared cache, the cache engine "
                "over Redis or Memcached, or the file engine on shared storage. Ignore this "
                "if the site runs as a single process (suppress djust.C031)."
            ),
            id="djust.C031",
            fix_hint=(
                "Set `SESSION_ENGINE = 'django.contrib.sessions.backends.db'`, or point "
                "`CACHES[%r]` at a shared cache such as `django.core.cache.backends.redis."
                "RedisCache`." % alias
            ),
        )
    )


#: Channel layers that deliver only within the process that sent the message.
_IN_MEMORY_LAYERS = (
    "channels.layers.InMemoryChannelLayer",
    "djust.layers.InMemoryChannelLayer",
    "djust.layers.MultiLoopInMemoryChannelLayer",
)


def _check_in_memory_channel_layer(errors: list[CheckMessage]) -> None:
    """C032 — the channel layer reaches only this process's sockets (#4104).

    ``push_to_view``, broadcasts, presence updates and ``db_notify`` travel
    over the channel layer. An in-memory layer delivers within one process, so
    with several processes a message never reaches a socket another process
    holds, and nothing fails. Reported with ``DEBUG`` off only.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C032") or not _is_production():
        return
    layers = getattr(settings, "CHANNEL_LAYERS", None)
    config = layers.get("default") if isinstance(layers, dict) else None
    if not isinstance(config, dict) or config.get("BACKEND") not in _IN_MEMORY_LAYERS:
        return
    errors.append(
        DjustWarning(
            "CHANNEL_LAYERS['default'] is %s, which delivers only within one process: with "
            "more than one process, push_to_view(), broadcasts, presence updates and "
            "db_notify never reach a socket another process holds." % config["BACKEND"],
            hint=(
                "Use channels_redis.core.RedisChannelLayer (or another shared layer) when "
                "the site runs more than one process. Ignore this for a single process "
                "(suppress djust.C032)."
            ),
            id="djust.C032",
            fix_hint=(
                "Set `CHANNEL_LAYERS = {'default': {'BACKEND': "
                "'channels_redis.core.RedisChannelLayer', 'CONFIG': {'hosts': [REDIS_URL]}}}`."
            ),
        )
    )


def _check_state_flush_reach(errors: list[CheckMessage]) -> None:
    """C046 (info) — a reconnect cannot ask another process to save (#4164).

    With the save interval on (the default, 2 seconds) a reconnect whose
    stored state is behind what the page showed asks the tab's old connection
    to save first. A connection in the same process is asked directly; one in
    another process only through a channel layer shared between processes.
    With no layer or an in-memory one, a reconnect that lands on another
    process restores what was last saved, up to one interval behind, and the
    old connection's later save is refused. Whether the site runs more than
    one process cannot be seen from settings, so this is information, with
    ``DEBUG`` off only.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C046") or not _is_production():
        return
    try:
        from djust import _save_policy
    except ImportError:
        return
    if _save_policy.state_save_interval() <= 0:
        return
    layers = getattr(settings, "CHANNEL_LAYERS", None)
    config = layers.get("default") if isinstance(layers, dict) else None
    backend = config.get("BACKEND") if isinstance(config, dict) else None
    if backend is not None and backend not in _IN_MEMORY_LAYERS:
        return
    errors.append(
        DjustInfo(
            "The state save interval is on and CHANNEL_LAYERS['default'] is %s: a reconnect "
            "that lands on another process cannot ask the tab's old connection to save, "
            "so it restores the last save, up to %s seconds behind what the page showed."
            % (backend or "not set", _save_policy.state_save_interval()),
            hint=(
                "With more than one process, use a channel layer shared between them "
                "(channels_redis). With one process, ignore this (suppress djust.C046), "
                "or set DJUST_STATE_SAVE_INTERVAL = 0 to save every turn before its reply."
            ),
            id="djust.C046",
            fix_hint=(
                "Set `CHANNEL_LAYERS = {'default': {'BACKEND': "
                "'channels_redis.core.RedisChannelLayer', 'CONFIG': {'hosts': [REDIS_URL]}}}`."
            ),
        )
    )


def _check_memory_presence_backend(errors: list[CheckMessage]) -> None:
    """C033 — presence is counted per process (#4104).

    The ``memory`` presence backends keep who is online in the process, so
    with several processes each counts only the sockets it holds. Reported
    with ``DEBUG`` off when a LiveView uses ``PresenceMixin``.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C033") or not _is_production():
        return
    config = getattr(settings, "DJUST_CONFIG", None) or {}
    backend = config.get("PRESENCE_BACKEND", "memory") if isinstance(config, dict) else "memory"
    if backend not in ("memory", "tenant_memory"):
        return
    try:
        from djust.live_view import LiveView
        from djust.presence import PresenceMixin
    except ImportError:
        return
    views = sorted(
        "%s.%s" % (cls.__module__, cls.__qualname__)
        for cls in _walk_subclasses(LiveView)
        if issubclass(cls, PresenceMixin) and not _is_framework_internal_class(cls)
    )
    if not views:
        return
    shown = ", ".join(views[:3]) + (" and %d more" % (len(views) - 3) if len(views) > 3 else "")
    errors.append(
        DjustWarning(
            "The presence backend is %r, which counts only this process's sockets: with "
            "more than one process each process sees its own users online (used by %s)."
            % (backend, shown),
            hint=(
                "Set DJUST_CONFIG['PRESENCE_BACKEND'] to 'redis' (or 'tenant_redis') with a "
                "shared channel layer when the site runs more than one process. Ignore this "
                "for a single process (suppress djust.C033)."
            ),
            id="djust.C033",
            fix_hint="Set `DJUST_CONFIG['PRESENCE_BACKEND'] = 'redis'`.",
        )
    )


def _check_liveview_middleware(errors: list[CheckMessage]) -> None:
    """C026 — every ``LIVEVIEW_MIDDLEWARE`` entry is an importable ``async def`` (ADR-044).

    The turn-middleware chain is built on the first turn; a bad entry would
    otherwise fail every turn at runtime (each one raising
    ``ImproperlyConfigured``). Sync middleware is not supported: it would
    cost a thread hop on every turn.
    """
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    from ..turns import resolve_middleware

    if _is_check_suppressed("djust.C026"):
        return
    try:
        resolve_middleware(getattr(settings, "LIVEVIEW_MIDDLEWARE", None))
    except ImproperlyConfigured as exc:
        errors.append(
            DjustError(
                str(exc),
                hint=(
                    "LIVEVIEW_MIDDLEWARE is a list of dotted paths to "
                    "`async def mw(turn, next)` callables; every LiveView turn runs them."
                ),
                id="djust.C026",
                fix_hint=(
                    "Point each `LIVEVIEW_MIDDLEWARE` entry at an importable `async def "
                    "mw(turn, next)` function that returns `await next(turn)` or a "
                    "`djust.turns.Refuse` refusal."
                ),
            )
        )


def _check_unknown_extensions(errors: list) -> None:
    """C015 -- unknown adapter name in ``DJUST_CONFIG['extensions']`` (#2063).

    An unrecognized name is dropped at injection time rather than raising, so
    without this check a typo (``["charts"]``) is completely silent: no script
    tag, no error, and a hook that simply never mounts. This makes it loud at
    startup instead.
    """
    from ..config import get_djust_config
    from ..extensions import AVAILABLE_EXTENSIONS, get_configured_extensions

    if _is_check_suppressed("djust.C015"):
        return

    raw = get_djust_config().get("extensions", [])
    if raw and not isinstance(raw, (list, tuple)):
        errors.append(
            DjustError(
                "DJUST_CONFIG['extensions'] must be a list of adapter names, "
                f"got {type(raw).__name__}.",
                hint="Example: DJUST_CONFIG = {'extensions': ['chart']}",
                id="djust.C015",
            )
        )
        return

    known = sorted(AVAILABLE_EXTENSIONS)
    for name in get_configured_extensions():
        if name not in AVAILABLE_EXTENSIONS:
            errors.append(
                DjustError(
                    f"DJUST_CONFIG['extensions'] lists unknown adapter '{name}'. "
                    "It will be ignored -- no script is injected and the "
                    "adapter's hook never mounts.",
                    hint=(
                        f"Available adapters: {', '.join(known)}. "
                        "Suppress with DJUST_CONFIG = "
                        "{'suppress_checks': ['C015']}."
                    ),
                    id="djust.C015",
                )
            )


def _check_presence_backend(errors: list) -> None:
    """C019 -- unknown ``DJUST_CONFIG['PRESENCE_BACKEND']`` value (#2973).

    The presence registry raises ``ImproperlyConfigured`` for a value it does
    not know, on first use. Before #2973 it silently built the per-process
    memory backend (a typo, or ``tenant_redis``, which it did not accept), so
    cross-process presence quietly stopped working. The check reports the same
    value at startup, before the first presence call.
    """
    from ..backends.registry import KNOWN_PRESENCE_BACKENDS
    from ..config import get_djust_config

    if _is_check_suppressed("djust.C019"):
        return
    config = get_djust_config()
    if "PRESENCE_BACKEND" not in config:
        return  # unset: the registry's default (memory)
    value = config["PRESENCE_BACKEND"]
    if value in KNOWN_PRESENCE_BACKENDS:
        return  # ``None`` is not known: the registry raises for it too
    errors.append(
        DjustError(
            "DJUST_CONFIG['PRESENCE_BACKEND'] is %r, which djust does not know; "
            "the first presence call raises ImproperlyConfigured." % (value,),
            hint=(
                "Use one of: %s. Suppress with DJUST_CONFIG = "
                "{'suppress_checks': ['C019']}." % ", ".join(KNOWN_PRESENCE_BACKENDS)
            ),
            id="djust.C019",
            fix_hint=(
                "Set DJUST_CONFIG['PRESENCE_BACKEND'] to 'redis' or 'tenant_redis' for "
                "multi-process presence, or 'memory' for a single process."
            ),
        )
    )


_REDIS_CORE_LAYER = "channels_redis.core.RedisChannelLayer"
# channels_redis' core layer blocks on BZPOPMIN for this many seconds
# (``RedisChannelLayer.brpop_timeout``); redis-py 8's default socket_timeout
# is the same 5 s, so a host must set a longer one (20 is recommended, #3210).
_REDIS_BLOCKING_READ_SECONDS = 5


def _installed_redis_version() -> "str | None":
    """redis-py's installed version, read from metadata (never imports redis)."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("redis")
    except PackageNotFoundError:
        return None


def _redis_major(version: "str | None") -> int:
    try:
        return int(version.split(".")[0]) if version else 0
    except ValueError:
        return 0


def _url_socket_timeout(url: str) -> "tuple[bool, str | None]":
    """``(present, value)`` for a ``socket_timeout`` query option in a redis URL."""
    from urllib.parse import parse_qs, urlsplit

    values = parse_qs(urlsplit(url).query).get("socket_timeout")
    return (True, values[-1]) if values else (False, None)


def _redis_host_timeout_is_safe(host: Any) -> "bool | None":
    """Whether one channels_redis ``hosts`` entry reads with ``socket_timeout`` > 5 s.

    Returns ``None`` for a shape this check does not recognise (channels_redis
    reports those itself when it builds the layer). The precedence follows
    ``redis.ConnectionPool.from_url``: a ``socket_timeout`` in the URL query
    overrides the keyword, which overrides redis-py's default.
    """
    if isinstance(host, dict):
        present, timeout = False, None
        address = host.get("address")
        if isinstance(address, str):
            present, timeout = _url_socket_timeout(address)
        if not present and "socket_timeout" in host:
            present, timeout = True, host["socket_timeout"]
        if not present:
            return False
    elif isinstance(host, str):
        present, timeout = _url_socket_timeout(host)
        if not present:
            return False
    elif isinstance(host, (list, tuple)):
        # (host, port) tuples carry no connection options.
        return False
    else:
        return None
    if timeout is None:
        return True
    try:
        return float(timeout) > _REDIS_BLOCKING_READ_SECONDS
    except (TypeError, ValueError):
        return None  # redis-py rejects it when it connects


def _is_redis_core_layer(backend: Any) -> bool:
    """The core layer, or a project subclass of it (the pub/sub layer never blocks)."""
    if not isinstance(backend, str) or not backend:
        return False
    if backend == _REDIS_CORE_LAYER:
        return True
    if "." not in backend:
        return False
    try:
        from django.utils.module_loading import import_string

        core = import_string(_REDIS_CORE_LAYER)
        cls = import_string(backend)
    except Exception:  # noqa: BLE001 -- channels reports a bad BACKEND itself
        logger.debug("C023: could not import %s to check for a RedisChannelLayer subclass", backend)
        return False
    return isinstance(cls, type) and issubclass(cls, core)


def _check_redis_channel_layer_socket_timeout(errors: list) -> None:
    """C023 -- channels_redis core layer left at redis-py 8's 5 s socket timeout (#3199).

    redis-py 8 changed the default ``socket_timeout`` from ``None`` to 5 s,
    equal to the core layer's ``BZPOPMIN`` timeout, so an idle consumer's read
    times out and its WebSocket closes (django/channels_redis#422). Settings
    shapes channels_redis itself would reject are skipped, never raised on.
    """
    from django.conf import settings

    if _is_check_suppressed("djust.C023"):
        return
    redis_version = _installed_redis_version()
    if _redis_major(redis_version) < 8:
        return
    layers = getattr(settings, "CHANNEL_LAYERS", None)
    if not isinstance(layers, dict):
        return
    affected = []
    for alias, layer in layers.items():
        if not isinstance(layer, dict) or not _is_redis_core_layer(layer.get("BACKEND")):
            continue
        config = layer.get("CONFIG")
        if config is None:
            config = {}
        if not isinstance(config, dict):
            continue
        hosts = config.get("hosts")
        if not hosts:
            # channels_redis defaults to localhost:6379 with no connection options.
            affected.append(alias)
            continue
        if not isinstance(hosts, (list, tuple)):
            continue  # channels_redis raises "You must pass a list of Redis hosts"
        if any(_redis_host_timeout_is_safe(h) is False for h in hosts):
            affected.append(alias)
    if not affected:
        return
    errors.append(
        DjustWarning(
            "CHANNEL_LAYERS %s: channels_redis' RedisChannelLayer keeps redis-py %s's "
            "default socket_timeout (5 s), which equals the layer's blocking-read "
            "timeout, so idle WebSockets are dropped every few seconds."
            % (", ".join(repr(a) for a in affected), redis_version),
            hint=(
                "Use the dict host form with a longer timeout (20 is recommended), e.g. "
                '"hosts": [{"address": REDIS_URL, "socket_timeout": 20}] '
                "(see django/channels_redis#422), or pin redis<8. Suppress with "
                "DJUST_CONFIG = {'suppress_checks': ['C023']}."
            ),
            id="djust.C023",
            fix_hint=(
                "In CHANNEL_LAYERS, give every channels_redis host a socket_timeout "
                'above 5 s (20 is recommended): "hosts": [{"address": REDIS_URL, '
                '"socket_timeout": 20}].'
            ),
        )
    )


def _classify_templates_entries() -> list[tuple[bool, bool]]:
    """Return ``(is_djust, is_django)`` for each usable ``TEMPLATES`` entry.

    Backend classes are resolved with ``import_string`` (Django's
    ``_contains_subclass`` idiom in ``admin/checks.py`` — an unimportable
    ``BACKEND`` is skipped because Django's ``templates.E001``-family owns
    that report). Malformed entries (non-dict, non-string ``BACKEND``) are
    skipped for the same reason.
    """
    from django.conf import settings
    from django.template.backends.django import DjangoTemplates
    from django.utils.module_loading import import_string

    from djust.template.backend import DjustTemplateBackend

    templates = getattr(settings, "TEMPLATES", None)
    if not isinstance(templates, (list, tuple)):
        return []

    classified: list[tuple[bool, bool]] = []
    for tpl in templates:
        if not isinstance(tpl, dict):
            continue
        backend = tpl.get("BACKEND")
        if not isinstance(backend, str):
            continue
        try:
            cls = import_string(backend)
        except ImportError:
            continue
        if not inspect.isclass(cls):
            continue
        classified.append(
            (
                issubclass(cls, DjustTemplateBackend),
                issubclass(cls, DjangoTemplates),
            )
        )
    return classified


def _check_templates_shape(errors: list) -> None:
    """C016 — the ``TEMPLATES`` shape djust needs (#2562).

    C016 fires when a ``DjustTemplateBackend`` entry is present and either
    (a) a ``DjangoTemplates`` entry PRECEDES it — Django tries engines in
    list order, so the Django engine shadows djust for every template it
    can find — or (b) there is no ``DjangoTemplates`` entry at all while
    ``django.contrib.admin`` / ``admindocs`` is installed (their templates
    need the Django engine; Django's ``admin.E403`` reports the gap without
    the placement advice). A djust-only project without admin — the
    ``djust new`` default scaffold — is silent.

    There is deliberately NO duplicate-``NAME`` check here (the issue's
    proposed C017): Django reports that itself. ``EngineHandler.templates``
    raises ``ImproperlyConfigured("Template engine aliases aren't unique")``
    and, on every supported Django, ``manage.py check`` reaches it before any
    djust check could print — ``django/core/checks/templates.py``
    (``check_templates`` iterates ``engines.all()``) and
    ``django/contrib/admin/checks.py`` (``check_dependencies``) both trigger
    it, aborting the check run with that traceback. A djust check for it
    would never be observable (the decorative-check class, v1.0.8-1 rule).
    """
    from django.conf import settings

    entries = _classify_templates_entries()
    if not entries:
        return

    if not _is_check_suppressed("djust.C016"):
        djust_idx = [i for i, (is_djust, _d) in enumerate(entries) if is_djust]
        django_idx = [i for i, (_j, is_django) in enumerate(entries) if is_django]
        if djust_idx:
            first_djust = djust_idx[0]
            if any(i < first_djust for i in django_idx):
                errors.append(
                    DjustWarning(
                        "TEMPLATES lists a DjangoTemplates backend before "
                        "DjustTemplateBackend, so every template the Django engine "
                        "can find is rendered by Django and never reaches djust.",
                        hint=(
                            "Django tries engines in TEMPLATES order. Put the "
                            "DjustTemplateBackend entry first and the DjangoTemplates "
                            "entry after it as the fallback for admin and contrib "
                            "templates (the shape `djust new --with-db` emits). "
                            "Suppress with DJUST_CONFIG = {'suppress_checks': ['C016']}."
                        ),
                        id="djust.C016",
                        fix_hint=(
                            "Reorder TEMPLATES so the "
                            "'djust.template.backend.DjustTemplateBackend' entry precedes "
                            "'django.template.backends.django.DjangoTemplates'."
                        ),
                    )
                )
            elif not django_idx:
                installed = list(getattr(settings, "INSTALLED_APPS", []))
                if _admin_installed(installed):
                    errors.append(
                        DjustWarning(
                            "TEMPLATES has a DjustTemplateBackend entry but no "
                            "DjangoTemplates entry after it; the admin / admindocs "
                            "templates cannot render.",
                            hint=(
                                "Add a 'django.template.backends.django.DjangoTemplates' "
                                "entry AFTER the djust entry with APP_DIRS=False and the "
                                "app_directories loader, as the djust scaffold does. "
                                "Django's admin.E403 reports the same gap. "
                                "Suppress with DJUST_CONFIG = {'suppress_checks': ['C016']}."
                            ),
                            id="djust.C016",
                            fix_hint=(
                                "Append the DjangoTemplates fallback entry to TEMPLATES "
                                "after the DjustTemplateBackend entry."
                            ),
                        )
                    )
            missing = _missing_admin_context_processors(settings) if first_djust == 0 else []
            if missing:
                # #2883: the djust entry renders the admin but lacks its processors.
                errors.append(
                    DjustWarning(
                        "The DjustTemplateBackend entry comes first and renders the "
                        "admin's templates, but its OPTIONS['context_processors'] lacks "
                        "%s; the admin index fails (KeyError: 'user') without the auth "
                        "processor." % ", ".join(missing),
                        hint=(
                            "Add the missing processors to the djust entry's "
                            "OPTIONS['context_processors'], as `djust new --with-db` does. "
                            "Suppress with DJUST_CONFIG = {'suppress_checks': ['C016']}."
                        ),
                        id="djust.C016",
                        fix_hint=(
                            "In TEMPLATES, add %s to the DjustTemplateBackend entry's "
                            "OPTIONS['context_processors']."
                            % ", ".join("'%s'" % p for p in missing)
                        ),
                    )
                )


# The context processors the Django admin's templates read (``user``, ``perms``,
# ``request``, ``messages``). Django's own admin.E402/E404/W411 look only at
# DjangoTemplates entries, so a djust-first TEMPLATES passes them while the
# admin (rendered by the djust engine) lacks the variables (#2883).
_ADMIN_CONTEXT_PROCESSORS = (
    "django.contrib.auth.context_processors.auth",
    "django.contrib.messages.context_processors.messages",
    "django.template.context_processors.request",
)


def _admin_installed(installed: list) -> bool:
    return "django.contrib.admin" in installed or "django.contrib.admindocs" in installed


def _missing_admin_context_processors(settings: Any) -> list:
    """The admin context processors the first djust entry lacks (#2883), or ``[]``.

    With ``DjustTemplateBackend`` first and ``APP_DIRS`` on, the djust engine
    finds and renders the admin's templates. Without the auth processor there
    is no ``user`` in their context and the admin index fails with
    ``KeyError: 'user'`` in ``{% get_admin_log %}``; ``/admin/login/`` still
    renders, so a shallow smoke test passes. Empty unless the admin is
    installed.
    """
    installed = list(getattr(settings, "INSTALLED_APPS", []))
    if not _admin_installed(installed):
        return []
    templates = getattr(settings, "TEMPLATES", None)
    if not isinstance(templates, (list, tuple)):
        return []
    from django.utils.module_loading import import_string

    from djust.template.backend import DjustTemplateBackend

    entry = None
    for tpl in templates:
        if not isinstance(tpl, dict) or not isinstance(tpl.get("BACKEND"), str):
            continue
        try:
            cls = import_string(tpl["BACKEND"])
        except ImportError:
            continue
        if inspect.isclass(cls) and issubclass(cls, DjustTemplateBackend):
            entry = tpl
            break
    if entry is None or not entry.get("APP_DIRS"):
        return []
    options = entry.get("OPTIONS") or {}
    configured = set(options.get("context_processors") or ())
    return [p for p in _ADMIN_CONTEXT_PROCESSORS if p not in configured]


# S005 reads each LiveView's source: ``_extract_exposed_state`` runs
# ``inspect.getsource`` + ``ast.parse`` per method, and ``getsourcelines(cls)``
# re-parses the class's whole module to find it. Those facts are fixed for a
# given class object, but ``check_configuration`` can run many times in one
# process (every test that calls it scans every LiveView subclass alive), so
# they are kept per class. Weak keys: a collected class drops its entry, and a
# new class can never inherit one through a reused ``id``.
_S005_SOURCE_FACTS: "weakref.WeakKeyDictionary[type, tuple[bool, str, Optional[int]]]" = (
    weakref.WeakKeyDictionary()
)


def _s005_source_facts(
    cls: type, extract_exposed_state: Callable[[type], dict[str, Any]]
) -> tuple[bool, str, Optional[int]]:
    """Return ``(exposes_state, source_file, source_line)`` for S005.

    ``source_file``/``source_line`` are only looked up when the class exposes
    state, as before (``""``/``None`` otherwise or when unavailable).
    """
    try:
        return _S005_SOURCE_FACTS[cls]
    except (KeyError, TypeError):
        pass
    exposed = bool(extract_exposed_state(cls))
    cls_file = ""
    cls_line: Optional[int] = None
    if exposed:
        try:
            cls_file = inspect.getfile(cls) if hasattr(cls, "__module__") else ""
        except (OSError, TypeError):
            cls_file = ""
        try:
            cls_line = inspect.getsourcelines(cls)[1]
        except (OSError, TypeError):
            cls_line = None
    facts = (exposed, cls_file, cls_line)
    try:
        _S005_SOURCE_FACTS[cls] = facts
    except TypeError:
        # A class that cannot be weakly referenced is not cached; its facts are
        # recomputed on the next check run, which is only slower.
        logger.debug("S005 source facts not cached for %s: not weak-referenceable", cls)
    return facts


# ---------------------------------------------------------------------------
# Configuration checks (C0xx)
# ---------------------------------------------------------------------------


@register("djust")
def check_configuration(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """Validate Django settings required by djust."""
    from django.conf import settings

    errors: list[CheckMessage] = []

    # C001 -- ASGI_APPLICATION not set
    if not getattr(settings, "ASGI_APPLICATION", None):
        errors.append(
            DjustError(
                "ASGI_APPLICATION is not set.",
                hint="Add ASGI_APPLICATION to your settings (e.g. 'myproject.asgi.application').",
                id="djust.C001",
                fix_hint="Add `ASGI_APPLICATION = 'myproject.asgi.application'` to your Django settings file.",
            )
        )

    # C002 -- CHANNEL_LAYERS not configured
    channel_layers = getattr(settings, "CHANNEL_LAYERS", None)
    if not channel_layers:
        errors.append(
            DjustError(
                "CHANNEL_LAYERS is not configured.",
                hint=(
                    "djust requires Django Channels. Add CHANNEL_LAYERS to your settings. "
                    "For development: CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}"
                ),
                id="djust.C002",
                fix_hint=(
                    "Add `CHANNEL_LAYERS = {'default': "
                    "{'BACKEND': 'channels.layers.InMemoryChannelLayer'}}` "
                    "to your Django settings file."
                ),
            )
        )

    # C003 -- daphne ordering in INSTALLED_APPS
    installed = list(getattr(settings, "INSTALLED_APPS", []))
    has_daphne = "daphne" in installed
    has_staticfiles = "django.contrib.staticfiles" in installed
    if has_daphne and has_staticfiles:
        if installed.index("daphne") > installed.index("django.contrib.staticfiles"):
            errors.append(
                DjustWarning(
                    "'daphne' should be listed before 'django.contrib.staticfiles' in INSTALLED_APPS.",
                    hint="Move 'daphne' above 'django.contrib.staticfiles' so it can override the runserver command.",
                    id="djust.C003",
                    fix_hint=(
                        "In INSTALLED_APPS, move `'daphne'` before "
                        "`'django.contrib.staticfiles'` in your Django settings file."
                    ),
                )
            )
    elif not has_daphne and not _is_check_suppressed("djust.C003"):
        # #1630: only fire C003 when NO ASGI server is detected. djust's
        # canonical recommendation is uvicorn (README + djust-start), not
        # daphne — so projects with uvicorn or hypercorn installed should
        # not get nagged to install daphne.
        if not _root._has_asgi_server():  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)
            errors.append(
                DjustInfo(
                    "No ASGI server detected (daphne, uvicorn, or hypercorn).",
                    hint="Install one — uvicorn is recommended: "
                    "`pip install 'uvicorn[standard]'`. "
                    "Suppress this check with DJUST_CONFIG = {'suppress_checks': ['C003']}.",
                    id="djust.C003",
                    fix_hint="Install uvicorn: `uv pip install 'uvicorn[standard]'`.",
                )
            )

    # C004 -- djust not in INSTALLED_APPS
    if "djust" not in installed:
        errors.append(
            DjustError(
                "'djust' is not in INSTALLED_APPS.",
                hint="Add 'djust' to INSTALLED_APPS.",
                id="djust.C004",
                fix_hint="Add `'djust'` to INSTALLED_APPS in your Django settings file.",
            )
        )

    # C010 -- Tailwind CDN in production
    if not settings.DEBUG:
        _root._check_tailwind_cdn_in_production(errors)  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)

    # C011 -- Missing compiled CSS
    _root._check_missing_compiled_css(errors)  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)

    # C012 -- Manual client.js in base templates
    _root._check_manual_client_js(errors)  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)

    # C013 -- Stale collectstatic copy of client.min.js (closes #1088)
    _check_stale_collected_client(errors)

    # C014 -- Multi-tenant ASGI without TENANT_LIMIT_SET_CALLS (closes #1556)
    _check_multi_tenant_asgi_set_calls(errors)

    # C015 -- Unknown adapter name in DJUST_CONFIG['extensions'] (#2063)
    _check_unknown_extensions(errors)

    # C016 -- TEMPLATES backend order / DjangoTemplates fallback (#2562)
    _check_templates_shape(errors)

    # C019 -- Unknown DJUST_CONFIG['PRESENCE_BACKEND'] value (#2973)
    _check_presence_backend(errors)

    # C023 -- channels_redis core layer at redis-py 8's 5 s socket timeout (#3199)
    _check_redis_channel_layer_socket_timeout(errors)

    # S006 -- DJUST_TENANTS['STRICT_MODE']=False disables fail-closed tenancy
    _check_tenant_strict_mode_disabled(errors)

    # C021 -- LIVEVIEW_CONFIG['worker_threads'] has an undocumented value (#3074)
    _check_worker_threads(errors)

    # C020 -- DJUST_SERVER_STATE_MAX_AGE out of range (ADR-038 E2-9)
    _check_server_state_max_age(errors)

    # C024 -- DJUST_EXPLICIT_STATE_SAVE_TIMEOUT out of range (#3200)
    _check_explicit_state_save_timeout(errors)

    # C043 -- DJUST_UNSUPPLIED_NAMES is not "debug" / "warn" / "error" (#4279)
    _check_unsupplied_names_mode(errors)

    # C044 -- inclusion tag in a djust_childless library (#4302, DEBUG only)
    _check_childless_inclusion_tags(errors)

    # C025 -- DJUST_WS_PATH is not a root-relative path (#3186)
    _check_ws_path(errors)
    _check_liveview_middleware(errors)

    # C028 -- LIVEVIEW_CONFIG['http_fallback_background_timeout'] is not None or a number > 0
    _check_http_fallback_background_timeout(errors)

    # C029 -- LIVEVIEW_CONFIG['query_budget'] is not None / "off" / "warn" / "error"
    _check_query_budget_mode(errors)

    # C030 -- persist="server" state with a session engine that cannot hold it (#4092)
    _check_server_state_session_engine(errors)

    # C034 / C035 -- saved view state: an engine that cannot hold it, a switch
    # that is not a bool (#4128)
    _check_automatic_state_session_engine(errors)
    _check_automatic_state_switch(errors)
    _check_state_store(errors)

    # C039 -- csp_strict and its alias csp_strict_styles set to different values (#4146)
    _check_csp_strict_alias(errors)

    # C040 / C041 -- the state save interval (design: save frequency)
    _check_state_save_interval(errors)
    _check_database_side_writes(errors)

    # C031 -- the session store is a cache local to one process (#4103)
    _check_process_local_session_cache(errors)

    # C032 / C033 -- in-memory channel layer, memory presence backend (#4104)
    _check_in_memory_channel_layer(errors)
    _check_memory_presence_backend(errors)
    # C046 -- a reconnect cannot ask another process to save (#4164)
    _check_state_flush_reach(errors)

    # C005 -- WebSocket routes missing AuthMiddlewareStack
    # A001 -- WebSocket routes missing AllowedHostsOriginValidator (#659)
    asgi_path = getattr(settings, "ASGI_APPLICATION", None)
    if asgi_path:
        try:
            module_path, attr = asgi_path.rsplit(".", 1)
            asgi_app = getattr(import_module(module_path), attr)
            # ProtocolTypeRouter stores routes in .application_mapping
            app_map = getattr(asgi_app, "application_mapping", None)
            if app_map and "websocket" in app_map:
                ws_app = app_map["websocket"]
                # Walk the middleware chain looking for Auth/DjustMiddlewareStack
                # AND for AllowedHostsOriginValidator (defence-in-depth to #653).
                has_middleware = False
                has_origin_validator = False
                current = ws_app
                for _ in range(10):  # bounded walk
                    cls_name = type(current).__name__
                    # `getattr` with a default (#2488). The `or ""` already
                    # covered a `__module__` that is `None`; it does not cover
                    # one that is ABSENT, which is what a `type()`-built ASGI
                    # wrapper has — and this walk runs during `manage.py check`,
                    # so the raise would be a startup crash.
                    mod_name = getattr(type(current), "__module__", None) or ""
                    # #659 A001 — check for OriginValidator (any flavor)
                    if "originvalidator" in cls_name.lower():
                        has_origin_validator = True
                    if "auth" in cls_name.lower() or "auth" in mod_name.lower():
                        has_middleware = True
                    if "session" in cls_name.lower() or "session" in mod_name.lower():
                        # DjustMiddlewareStack wraps SessionMiddlewareStack
                        has_middleware = True
                    # Follow common wrapper patterns
                    inner = getattr(current, "inner", None) or getattr(current, "application", None)
                    if inner is None or inner is current:
                        break
                    current = inner
                if not has_middleware:
                    errors.append(
                        DjustWarning(
                            "WebSocket routes are not wrapped with AuthMiddlewareStack "
                            "or DjustMiddlewareStack.",
                            hint=(
                                "Without middleware, request.session is unavailable in "
                                "LiveView mount() over WebSocket. Wrap your URLRouter: "
                                "AuthMiddlewareStack(URLRouter(...)) for apps with auth, "
                                "or DjustMiddlewareStack(URLRouter(...)) for apps without."
                            ),
                            id="djust.C005",
                            fix_hint=(
                                "In your ASGI routing file, wrap your WebSocket URLRouter with "
                                "`AuthMiddlewareStack(URLRouter(...))` or "
                                "`DjustMiddlewareStack(URLRouter(...))`."
                            ),
                        )
                    )
                if not has_origin_validator:
                    errors.append(
                        DjustError(
                            "WebSocket routes are not wrapped in an Origin validator; "
                            "the app is vulnerable to Cross-Site WebSocket Hijacking (CSWSH).",
                            hint=(
                                "Any cross-origin page on the internet can open a WebSocket "
                                "connection to your app, mount any LiveView, and dispatch events "
                                "from a victim browser. Wrap the WebSocket router in "
                                "djust.routing.DjustOriginValidator, which compares the full "
                                "origin (DjustMiddlewareStack does this by default). "
                                "Prerequisite: settings.ALLOWED_HOSTS must not contain '*'."
                            ),
                            id="djust.A001",
                            fix_hint=(
                                "Wrap your WebSocket router: "
                                '"websocket": DjustOriginValidator(AuthMiddlewareStack(URLRouter(...))). '
                                "Or update DjustMiddlewareStack — since djust 0.4.1 it wraps "
                                "the origin validator by default."
                            ),
                        )
                    )
        except Exception:
            pass  # Don't fail the check if ASGI app can't be introspected

    # A010/A011/A012 -- ALLOWED_HOSTS wildcard footguns (#659)
    allowed_hosts = list(getattr(settings, "ALLOWED_HOSTS", []) or [])
    # Proxy-trusted escape hatch (#890): a deployer behind AWS ALB / Cloudflare /
    # Fly.io / similar L7 load balancers can't enumerate rotating task private IPs.
    # If both SECURE_PROXY_SSL_HEADER and DJUST_TRUSTED_PROXIES are set, the
    # deployer is explicitly asserting a trusted proxy terminates requests, so
    # the wildcard Host check at the Django layer is redundant.
    trusted_proxies = getattr(settings, "DJUST_TRUSTED_PROXIES", None)
    proxy_ssl_header = getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
    proxy_trusted = bool(trusted_proxies) and bool(proxy_ssl_header)
    if _is_production() and not proxy_trusted:
        if "*" in allowed_hosts and len(allowed_hosts) == 1:
            errors.append(
                DjustError(
                    "ALLOWED_HOSTS contains only '*' in production.",
                    hint=(
                        "Wildcard ALLOWED_HOSTS disables Django's Host header defense "
                        "entirely. Combined with AllowedHostsOriginValidator this also "
                        "re-opens CSWSH (#653) because the validator reads ALLOWED_HOSTS. "
                        "Set ALLOWED_HOSTS to explicit hostnames, or set "
                        "DJUST_TRUSTED_PROXIES + SECURE_PROXY_SSL_HEADER if you're behind "
                        "a trusted proxy (AWS ALB, Cloudflare, Fly.io, etc.)."
                    ),
                    id="djust.A010",
                    fix_hint=(
                        "In settings.py, set ALLOWED_HOSTS to the explicit hostnames your "
                        "app serves (e.g. ['myapp.example.com', 'api.example.com']). "
                        "Or, if you're behind a trusted L7 load balancer, set both "
                        "SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https') and "
                        "DJUST_TRUSTED_PROXIES=['<proxy-identifier>'] to suppress A010."
                    ),
                )
            )
        elif "*" in allowed_hosts and len(allowed_hosts) > 1:
            errors.append(
                DjustError(
                    "ALLOWED_HOSTS has '*' mixed with explicit hosts — the wildcard makes "
                    "the other entries meaningless.",
                    hint=(
                        "Django accepts any Host header as soon as '*' is present, so "
                        "listing 'myapp.example.com' alongside '*' is a common footgun — "
                        "the explicit host is ignored. Remove '*' and keep only the "
                        "explicit hostnames, or set DJUST_TRUSTED_PROXIES + "
                        "SECURE_PROXY_SSL_HEADER if you're behind a trusted proxy."
                    ),
                    id="djust.A011",
                    fix_hint=(
                        "In settings.py, remove '*' from ALLOWED_HOSTS and keep only the "
                        "explicit hostnames. Or, if you're behind a trusted L7 load "
                        "balancer, set both SECURE_PROXY_SSL_HEADER and "
                        "DJUST_TRUSTED_PROXIES to suppress A011."
                    ),
                )
            )
        if getattr(settings, "USE_X_FORWARDED_HOST", False) and "*" in allowed_hosts:
            errors.append(
                DjustError(
                    "USE_X_FORWARDED_HOST=True combined with wildcard ALLOWED_HOSTS enables "
                    "Host header injection.",
                    hint=(
                        "USE_X_FORWARDED_HOST makes Django trust the X-Forwarded-Host header, "
                        "which attackers control. With wildcard ALLOWED_HOSTS there is no "
                        "validation. Set ALLOWED_HOSTS to explicit hostnames."
                    ),
                    id="djust.A012",
                )
            )

    # A014 -- SECRET_KEY still has the insecure scaffold prefix in production
    secret_key = getattr(settings, "SECRET_KEY", "") or ""
    if _is_production() and secret_key.startswith("django-insecure-"):
        errors.append(
            DjustError(
                "SECRET_KEY starts with 'django-insecure-' in production.",
                hint=(
                    "The scaffold default SECRET_KEY is a placeholder meant to be replaced "
                    "before deployment. An attacker who knows the value (anyone with access "
                    "to the source repo) can forge session cookies and password-reset tokens."
                ),
                id="djust.A014",
                fix_hint=(
                    "Generate a new SECRET_KEY with "
                    '`python -c "from django.core.management.utils import get_random_secret_key; '
                    'print(get_random_secret_key())"` and load it from an environment variable.'
                ),
            )
        )

    # A020 -- LOGIN_REDIRECT_URL is a single hardcoded path but the project has roles
    login_redirect = getattr(settings, "LOGIN_REDIRECT_URL", None)
    if isinstance(login_redirect, str) and _root._has_multiple_permission_groups(settings):  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)
        errors.append(
            DjustWarning(
                "LOGIN_REDIRECT_URL is a single hardcoded path (%r) but the project has "
                "multiple auth groups/permissions. All roles will be redirected to the "
                "same page after login — both a UX problem and a strong signal that "
                "per-role access control wasn't considered." % login_redirect,
                hint=(
                    "Use a custom LoginView.get_success_url() that picks a role-appropriate "
                    "landing URL, OR handle routing in the view layer with a redirect based "
                    "on request.user's group/permissions."
                ),
                id="djust.A020",
                fix_hint=(
                    "Subclass django.contrib.auth.views.LoginView and override get_success_url() "
                    "to return a role-specific path based on request.user."
                ),
            )
        )

    # A030 -- django.contrib.admin without brute-force protection
    if "django.contrib.admin" in installed:
        brute_force_packages = {
            "axes",
            "defender",
            "brutebuster",
            "ratelimit",
            "django_ratelimit",
            "django_axes",
        }
        if not any(app in brute_force_packages for app in installed):
            errors.append(
                DjustWarning(
                    "django.contrib.admin is installed but no brute-force protection package "
                    "was detected in INSTALLED_APPS.",
                    hint=(
                        "The Django admin has no built-in rate limiting. Without a package "
                        "like django-axes, /admin/ is vulnerable to credential brute-force. "
                        "Install one of: django-axes, django-defender, django-brutebuster, "
                        "django-ratelimit."
                    ),
                    id="djust.A030",
                    fix_hint=(
                        "Install django-axes: `pip install django-axes`, then add 'axes' to "
                        "INSTALLED_APPS and 'axes.middleware.AxesMiddleware' to MIDDLEWARE."
                    ),
                )
            )

    # S004 -- DEBUG=True with non-localhost ALLOWED_HOSTS
    if getattr(settings, "DEBUG", False):
        allowed = getattr(settings, "ALLOWED_HOSTS", [])
        non_local = [
            h
            for h in allowed
            if h not in ("localhost", "127.0.0.1", "::1", "[::1]", "", "*", ".localhost")
            and not h.startswith("192.168.")
            and not h.startswith("10.")
        ]
        if non_local:
            errors.append(
                DjustWarning(
                    "DEBUG=True with non-localhost ALLOWED_HOSTS: %s" % ", ".join(non_local),
                    hint="Ensure DEBUG is False in production or restrict ALLOWED_HOSTS to local addresses.",
                    id="djust.S004",
                    fix_hint=(
                        "Set `DEBUG = False` in your production settings, or remove "
                        "non-localhost entries from ALLOWED_HOSTS."
                    ),
                )
            )

        # A031 -- observability endpoints wired but the localhost middleware
        # is not installed (defense-in-depth recommendation; the in-view gate
        # in observability.views._gate is the authoritative localhost check,
        # so this is a WARNING, not an error). Finding #9.
        try:
            from django.urls import NoReverseMatch, reverse

            try:
                reverse("djust_observability:health")
                _obs_wired = True
            except NoReverseMatch:
                _obs_wired = False
            if _obs_wired:
                mw = getattr(settings, "MIDDLEWARE", []) or []
                if not any("LocalhostOnlyObservabilityMiddleware" in m for m in mw):
                    errors.append(
                        DjustWarning(
                            "djust observability endpoints (_djust/observability/) are "
                            "wired but LocalhostOnlyObservabilityMiddleware is not in "
                            "MIDDLEWARE.",
                            hint=(
                                "The endpoints self-gate to localhost in-view, so this is "
                                "defense-in-depth — but the middleware rejects non-localhost "
                                "requests before the view runs. Add it under DEBUG."
                            ),
                            id="djust.A031",
                            fix_hint=(
                                "In settings.py under `if DEBUG:` add "
                                "'djust.observability.middleware.LocalhostOnlyObservabilityMiddleware' "
                                "to the start of MIDDLEWARE."
                            ),
                        )
                    )
        except Exception:  # noqa: BLE001 — never let a check crash the suite
            pass

    # S005 -- LiveView exposes state without authentication
    try:
        from djust.live_view import LiveView
        from djust.management.commands.djust_audit import _extract_exposed_state

        for cls in _walk_subclasses(LiveView):
            module = getattr(cls, "__module__", "") or ""
            if is_djust_module(module):
                if "test" not in module and "example" not in module:
                    continue

            login_req = getattr(cls, "login_required", None)
            perm_req = getattr(cls, "permission_required", None)
            # Check if auth has been addressed (True/False) vs unaddressed (None).
            # login_required = False means "intentionally public", so skip warning.
            if login_req is not None or perm_req is not None:
                continue  # View has auth configured

            # Check if check_permissions is overridden
            has_custom_check = False
            for klass in cls.__mro__:
                if klass.__name__ in ("LiveView", "LiveComponent", "object"):
                    break
                if "check_permissions" in klass.__dict__:
                    has_custom_check = True
                    break
            if has_custom_check:
                continue

            # Check for dispatch-based auth mixins (e.g. LoginRequiredMixin)
            from djust.management.commands.djust_audit import _has_auth_mixin

            if _has_auth_mixin(cls):
                continue

            exposed, cls_file, cls_line = _s005_source_facts(cls, _extract_exposed_state)
            if exposed:
                cls_label = "%s.%s" % (cls.__module__, cls.__qualname__)
                errors.append(
                    DjustWarning(
                        "%s exposes state without authentication." % cls_label,
                        hint=(
                            "Add login_required = True or permission_required to protect "
                            "this view, or set login_required = False to acknowledge "
                            "public access."
                        ),
                        id="djust.S005",
                        fix_hint=(
                            "Add `login_required = True` as a class attribute on `%s`."
                            % cls.__qualname__
                        ),
                        file_path=cls_file,
                        line_number=cls_line,
                    )
                )
    except ImportError:
        pass  # LiveView not available (Rust extension not built)

    return errors
