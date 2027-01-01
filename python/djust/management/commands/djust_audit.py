"""
Management command for auditing all LiveViews and LiveComponents in a project.

Generates a comprehensive report of every LiveView and LiveComponent: what they
expose, how they're configured, and what decorators protect them.

Usage:
    python manage.py djust_audit --ast              # security + UI rules
    python manage.py djust_audit                  # pretty terminal output
    python manage.py djust_audit --json           # machine-readable JSON
    python manage.py djust_audit --app myapp      # filter to one Django app
    python manage.py djust_audit --verbose        # include template variable sub-paths
"""

import ast
import inspect
import json
import logging
import os
import textwrap
from collections.abc import Iterator
from typing import Any, Dict, Optional

from django.core.management.base import CommandParser, BaseCommand

# Shared class-introspection helpers live in djust.management._introspect so
# djust_audit and djust_typecheck stay in sync.
from djust.auth.any_of import permission_spec_to_document
from djust.management._introspect import app_label_for_class as _app_label_for_class
from djust.management._introspect import is_user_class as _is_user_class
from djust.management._introspect import walk_subclasses as _walk_subclasses

logger = logging.getLogger(__name__)

# Optional mixins that users explicitly add to their LiveView classes.
# Base LiveView already includes StreamsMixin, StreamingMixin,
# ModelBindingMixin, NavigationMixin — those are not interesting to report.
KNOWN_MIXINS = {
    "PresenceMixin",
    "TenantMixin",
    "TenantScopedMixin",
    "PWAMixin",
    "OfflineMixin",
    "SyncMixin",
    "FormMixin",
    "ModelFormMixin",
}

# Decorator keys stored in _djust_decorators (besides 'event_handler')
_DECORATOR_KEYS = {
    "debounce",
    "throttle",
    "rate_limit",
    "cache",
    "permission_required",
}


def _get_handler_metadata(
    cls: type, base_classes: Optional[list[type]] = None
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Event handler metadata of ``cls``, by name, without instantiating it.

    Handlers come from ``_parameter_metadata.declared_handlers``, the discovery
    dispatch uses (ADR-037 D1). A handler whose resolving declaration belongs
    to one of ``base_classes`` (e.g. ``update_model`` from ``ModelBindingMixin``
    on ``LiveView``) is framework surface, not the application's, and is skipped.
    """
    from djust._internal.transport.parameter_metadata import declared_handlers

    framework = {klass for base in base_classes or () for klass in base.__mro__}
    handlers = [h for h in declared_handlers(cls) if h.owner not in framework]
    for handler in sorted(handlers, key=lambda h: h.name):
        yield handler.name, vars(handler.function)["_djust_decorators"]


def _format_handler_params(handler_meta: dict[str, Any]) -> str:
    """Format handler parameters as a human-readable signature string."""
    eh = handler_meta.get("event_handler", {})
    params = eh.get("params", [])
    if not params and eh.get("accepts_kwargs"):
        return "**kwargs"
    parts = []
    for p in params:
        s = p["name"]
        ptype = p.get("type")
        if ptype:
            s = "%s: %s" % (s, ptype)
        if not p.get("required", True):
            default = p.get("default")
            if default == "":
                s += ' = ""'
            elif default is None:
                s += " = None"
            else:
                s += " = %s" % repr(default)
        parts.append(s)
    if eh.get("accepts_kwargs"):
        parts.append("**kwargs")
    return ", ".join(parts)


def _format_decorator_tags(handler_meta: dict[str, Any]) -> list[str]:
    """Return list of formatted decorator annotations like '@debounce(wait=0.3)'."""
    tags = []
    for key in sorted(_DECORATOR_KEYS):
        val = handler_meta.get(key)
        if val is None:
            continue
        if val is True:
            tags.append("@%s" % key)
        elif isinstance(val, dict):
            inner = ", ".join("%s=%s" % (k, v) for k, v in val.items() if v is not None)
            if inner:
                tags.append("@%s(%s)" % (key, inner))
            else:
                tags.append("@%s" % key)
        else:
            tags.append("@%s(%s)" % (key, val))
    return tags


def _extract_exposed_state(cls: type) -> dict[str, Any]:
    """Extract public state attributes set via self.xxx = ... using AST inspection.

    Walks the class MRO (stopping at LiveView/LiveComponent) and scans all
    non-dunder methods for ``self.xxx = ...`` assignments where ``xxx`` does
    not start with ``_``.  These are the attributes that get_context_data()
    will expose to the template context.

    Returns:
        dict mapping attribute name to {"source": method_name, "defined_in": class_qualname}
    """
    assigns: dict[str, Any] = {}  # name → {"source": method_name, "defined_in": qualname}

    for klass in cls.__mro__:
        # Stop at framework base classes — don't parse internals
        if klass.__name__ in ("LiveView", "LiveComponent", "object"):
            break

        for method_name, method in klass.__dict__.items():
            if method_name.startswith("__"):
                continue
            if not callable(method):
                continue

            try:
                source = inspect.getsource(method)
                source = textwrap.dedent(source)
                tree = ast.parse(source)
            except (OSError, TypeError, IndentationError, SyntaxError):
                continue

            for node in ast.walk(tree):
                targets = []
                if isinstance(node, ast.Assign):
                    targets = node.targets
                elif isinstance(node, ast.AugAssign):
                    targets = [node.target]

                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                        and not target.attr.startswith("_")
                    ):
                        if target.attr not in assigns:
                            assigns[target.attr] = {
                                "source": method_name,
                                "defined_in": klass.__qualname__,
                            }

    return assigns


def _has_auth_mixin(cls: type) -> bool:
    """Check if any class in the MRO provides auth via dispatch() or naming.

    Detects Django-style auth mixins (LoginRequiredMixin, etc.) and
    dispatch()-based patterns like djust-auth's LoginRequiredLiveViewMixin.
    """
    _AUTH_MIXIN_PATTERNS = ("LoginRequired", "PermissionRequired")
    _FRAMEWORK_BASES = frozenset(("LiveView", "LiveComponent", "View", "object"))
    for klass in cls.__mro__:
        if klass.__name__ in _FRAMEWORK_BASES:
            continue
        name = klass.__name__
        if any(pat in name for pat in _AUTH_MIXIN_PATTERNS):
            return True
        # Check for dispatch() override that likely does auth
        if "dispatch" in klass.__dict__ and klass.__name__ != cls.__name__:
            # A mixin that overrides dispatch is likely doing auth
            return True
    return False


def _extract_auth_info(cls: type) -> dict[str, Any]:
    """Extract authentication/authorization configuration from a class.

    Returns:
        dict with keys like 'login_required', 'permission_required',
        'permission_required_any' (one list per AnyOf group),
        'custom_check', 'dispatch_mixin'.
    """
    info: dict[str, Any] = {}
    if getattr(cls, "login_required", None):
        info["login_required"] = True
    perm = getattr(cls, "permission_required", None)
    if perm:
        # ``permission_required`` is the all-of list; each AnyOf group is a
        # list in ``permission_required_any`` (djust.auth.any_of).
        all_of, any_of = permission_spec_to_document(perm)
        if all_of:
            info["permission_required"] = all_of
        if any_of:
            info["permission_required_any"] = any_of
    # Check if check_permissions is overridden by a user class
    for klass in cls.__mro__:
        if klass.__name__ in ("LiveView", "LiveComponent", "object"):
            break
        if "check_permissions" in klass.__dict__:
            info["custom_check"] = True
            break
    # Check for dispatch-based auth mixins (e.g. LoginRequiredLiveViewMixin)
    if not info and _has_auth_mixin(cls):
        info["dispatch_mixin"] = True
    return info


def _audit_class(
    cls: type,
    cls_type: str,
    verbose: bool = False,
    base_classes: Optional[list[type]] = None,
) -> dict[str, Any]:
    """Introspect a LiveView or LiveComponent class and return an audit dict."""
    raw_template = getattr(cls, "template_name", None)
    # Only a string is a template. A class statement can no longer declare a
    # state() field named template_name (#4070), but one assigned to the class
    # afterwards, a property, or a super()-skipping mixin's field still reaches
    # here (python/djust/tests/test_reserved_state_names_4070.py).
    template: Any = raw_template if isinstance(raw_template, str) else None
    if template is None:
        if isinstance(getattr(cls, "template", None), str):
            template = "(inline)"
        else:
            template = "(none)"

    # Detect mixins from MRO
    mixins = [c.__name__ for c in cls.__mro__ if c.__name__ in KNOWN_MIXINS]

    # Gather handler info
    handlers = []
    for name, meta in _get_handler_metadata(cls, base_classes=base_classes):
        eh = meta.get("event_handler", {})
        handler_info = {
            "name": name,
            "params": _format_handler_params(meta),
            "description": eh.get("description", ""),
            "decorators": _format_decorator_tags(meta),
        }
        # Include raw rate_limit info for JSON output
        if "rate_limit" in meta:
            handler_info["rate_limit"] = meta["rate_limit"]
        handlers.append(handler_info)

    # Config flags
    config = {}
    tick = getattr(cls, "tick_every", None)
    if tick is not None:
        config["tick_every"] = tick
    temp_assigns = getattr(cls, "temporary_assigns", None)
    if temp_assigns:
        config["temporary_assigns"] = (
            list(temp_assigns.keys()) if isinstance(temp_assigns, dict) else temp_assigns
        )

    # Exposed state (always included — core security info)
    exposed_state = _extract_exposed_state(cls)

    # Template variable sub-paths (verbose only)
    template_vars = None
    if verbose:
        template_vars = _extract_vars(cls)

    # Auth info
    auth = _extract_auth_info(cls)

    result = {
        "class": "%s.%s" % (cls.__module__, cls.__qualname__),
        "type": cls_type,
        "template": template,
        "auth": auth,
        "mixins": mixins,
        "exposed_state": exposed_state,
        "handlers": handlers,
        "config": config,
    }

    if template_vars is not None:
        result["template_vars"] = template_vars

    # The declared query budget (#3701), read by the same ``declared_budget`` as
    # the smoke test, the run-time meter and the system check, so the listing says
    # what they enforce: the normalized budget (JSON-safe), or None plus the reason
    # it is invalid (a bad declaration never crashes the audit, and is never shown
    # as a budget).
    if cls_type == "LiveView":
        from djust._internal.transport.query_budget import declared_budget, is_declared

        result["query_budget"] = None
        if is_declared(cls):
            try:
                result["query_budget"] = declared_budget(cls).declared()
            except ValueError as exc:
                result["query_budget_error"] = str(exc)[:300]

    return result


def _describe_query_budget(audit: dict[str, Any]) -> str:
    """The ``Query budget:`` line for the report."""
    if audit.get("query_budget_error"):
        return "invalid: %s" % audit["query_budget_error"]
    budget = audit.get("query_budget")
    if budget is None:
        return "(none)"
    if not isinstance(budget, dict):
        return "%s (mount + first render)" % (budget,)
    parts = ["%s %s" % (key, budget[key]) for key in ("mount", "render", "event") if key in budget]
    events = budget.get("events")
    if events:
        parts.append("events " + ", ".join("%s %s" % (name, n) for name, n in events.items()))
    return ", ".join(parts) if parts else "(empty)"


def _extract_vars(cls: type) -> Optional[Any]:
    """Extract template variables using the Rust extension.

    The JIT's internal paths (a whole-read text path, a variable sort key) are
    taken out: the audit lists what the template reads (#3911/#3910)."""
    from djust._rust import extract_template_variables as _extract
    from djust.mixins.jit import public_template_paths

    def extract_template_variables(source: str) -> Any:
        return public_template_paths(_extract(source))

    template_name = getattr(cls, "template_name", None)
    if not isinstance(template_name, str) or not template_name:
        inline = getattr(cls, "template", None)
        if isinstance(inline, str) and inline:
            try:
                return extract_template_variables(inline)
            except Exception:
                return None
        return None

    # Try to resolve template file path via Django's template loader
    try:
        from django.template.loader import get_template

        t = get_template(template_name)
        # Django template objects have .origin.name for file path
        if hasattr(t, "origin") and hasattr(t.origin, "name"):
            with open(t.origin.name) as f:
                return extract_template_variables(f.read())
    except Exception:
        pass  # Template resolution may fail (missing file, syntax error) — non-fatal
    return None


class Command(BaseCommand):
    help = "Audit all LiveViews and LiveComponents in this project"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            dest="json_output",
            help="Output results as JSON (CI-friendly)",
        )
        parser.add_argument(
            "--app",
            type=str,
            dest="app_label",
            help="Only audit views in a specific Django app",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Include template variable sub-paths for exposed state",
        )
        parser.add_argument(
            "--permissions",
            type=str,
            dest="permissions_path",
            help=(
                "Path to a YAML permissions document (e.g. permissions.yaml). "
                "Validates every LiveView's auth config against the document "
                "and reports deviations (#657)."
            ),
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help=(
                "Exit non-zero on any --permissions finding (including "
                "undeclared views), any --a11y template finding, or a serious "
                "or critical --a11y --url violation. Intended for CI."
            ),
        )
        parser.add_argument(
            "--dump-permissions",
            action="store_true",
            dest="dump_permissions",
            help=(
                "Print a starter permissions.yaml seeded from the discovered "
                "views and exit. Review each entry before committing."
            ),
        )
        parser.add_argument(
            "--live",
            type=str,
            dest="live_url",
            help=(
                "Runtime security-header probe: fetch the given URL and "
                "validate HSTS, CSP, X-Frame-Options, cookies, plus probe "
                "publicly-accessible .git/.env and CSWSH defense (#661). "
                "Exit code 1 on any error finding, 0 otherwise."
            ),
        )
        parser.add_argument(
            "--paths",
            nargs="+",
            dest="live_paths",
            help=(
                "Additional paths or URLs to include in --live mode "
                "(e.g. '/auth/login/' '/api/'). Relative paths are joined "
                "against --live."
            ),
        )
        parser.add_argument(
            "--no-websocket-probe",
            action="store_true",
            dest="no_websocket_probe",
            help="Skip the WebSocket CSWSH probe in --live mode.",
        )
        parser.add_argument(
            "--header",
            action="append",
            dest="live_headers",
            default=[],
            help=(
                "Extra HTTP header to send with --live and --a11y --url requests, in "
                "'Name: Value' format. Repeatable. Use for staging "
                "environments behind basic auth or bearer tokens."
            ),
        )
        parser.add_argument(
            "--skip-path-probes",
            action="store_true",
            dest="skip_path_probes",
            help=(
                "Skip the information-disclosure path probes "
                "(/.git/config, /.env, /__debug__/). Useful behind WAFs "
                "that would 403 every request."
            ),
        )
        parser.add_argument(
            "--ast",
            action="store_true",
            dest="ast_mode",
            help=(
                "Run the AST security anti-pattern scanner (#660). Walks "
                "user Python and template files looking for IDOR, missing "
                "auth on state-mutating handlers, SQL string formatting, "
                "open redirects, and mark_safe/|safe abuse. Emits stable "
                "X001-X008 security codes and X101-X106 UI-component warnings (ADR-043)."
            ),
        )
        parser.add_argument(
            "--ast-path",
            type=str,
            dest="ast_path",
            default=None,
            help=(
                "Root directory for the AST scanner (default: the current "
                "working directory). Only used with --ast."
            ),
        )
        parser.add_argument(
            "--ast-exclude",
            nargs="+",
            dest="ast_exclude",
            default=[],
            help=(
                "Path prefixes (relative to --ast-path) to exclude from "
                "scanning. Useful for vendored code, generated files, and "
                "third-party packages."
            ),
        )
        parser.add_argument(
            "--ast-no-ui",
            action="store_true",
            dest="ast_no_ui",
            help="Skip the X1xx UI-component rules in --ast mode.",
        )
        parser.add_argument(
            "--ast-no-ui-cache",
            action="store_true",
            dest="ast_no_ui_cache",
            help="Do not write .djust/audit-ui.json after an --ast run.",
        )
        parser.add_argument(
            "--ast-no-templates",
            action="store_true",
            dest="ast_no_templates",
            help="Skip template (.html) scanning in --ast mode.",
        )
        parser.add_argument(
            "--a11y",
            action="store_true",
            dest="a11y_mode",
            help=(
                "Run the accessibility (Y0xx) audit (#1523). Regex-scans "
                "template files for missing accessible names, image alt "
                "text, form-control labels, positive tabindex, charts and "
                "svgs with no name, and colour-only legends. Emits "
                "stable Y001-Y006 finding codes. All findings are warnings: "
                "normal mode always exits 0; --strict exits 1 if any "
                "finding exists. With --url or --base-url, runs the "
                "rendered-page pass (axe-core in headless Chromium) instead."
            ),
        )
        parser.add_argument(
            "--url",
            action="append",
            dest="a11y_urls",
            default=[],
            help=(
                "With --a11y: audit this rendered page with axe-core (#3700). "
                "Repeatable. Needs the optional extra: pip install 'djust[a11y]'. "
                "--strict exits 1 on a serious or critical violation."
            ),
        )
        parser.add_argument(
            "--base-url",
            type=str,
            dest="a11y_base_url",
            default=None,
            help=(
                "With --a11y: origin of a running server (e.g. "
                "http://localhost:8000). Without --url, the rendered pass "
                "audits each route of the views declared in --permissions "
                "(default ./permissions.yaml); relative --url values join it."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        json_output = options.get("json_output", False)
        app_label = options.get("app_label")
        verbose = options.get("verbose", False)
        permissions_path = options.get("permissions_path")
        strict = options.get("strict", False)
        dump_permissions = options.get("dump_permissions", False)
        live_url = options.get("live_url")
        ast_mode = options.get("ast_mode", False)
        a11y_mode = options.get("a11y_mode", False)

        # --live: runtime probe (#661). Mutually informative with other modes
        # but runs independently — no LiveView collection needed.
        if live_url:
            if options.get("a11y_urls") or options.get("a11y_base_url"):
                self.stderr.write(
                    self.style.ERROR("--live cannot be combined with --a11y --url / --base-url")
                )
                raise SystemExit(2)
            self._run_live_audit(options)
            return None

        # --ast: static anti-pattern scanner (#660). Runs independently of
        # LiveView introspection — walks source files on disk.
        if ast_mode:
            self._run_ast_audit(options)
            return None

        # --a11y: accessibility (Y0xx) audit (#1523). Runs the Y-check
        # template scan independently of LiveView introspection.
        if a11y_mode:
            if options.get("a11y_urls") or options.get("a11y_base_url"):
                self._run_a11y_rendered_audit(options)
            else:
                self._run_a11y_audit(options)
            return None
        if options.get("a11y_urls") or options.get("a11y_base_url"):
            self.stderr.write(self.style.ERROR("--url / --base-url need --a11y"))
            raise SystemExit(2)

        audits = self._collect_audits(app_label, verbose)

        # --dump-permissions: print a starter YAML and exit
        if dump_permissions:
            from djust.permissions import (
                PermissionsDocumentError,
                dump_starter_document,
            )

            try:
                self.stdout.write(dump_starter_document(audits))
            except PermissionsDocumentError as exc:
                self.stderr.write(self.style.ERROR(str(exc)))
                raise SystemExit(1) from exc
            return None

        # --permissions: validate against a committed permissions document
        findings = []
        if permissions_path:
            findings = self._run_permissions_check(audits, permissions_path)

        if json_output:
            self._output_json(audits, findings=findings)
        else:
            self._output_pretty(audits, findings=findings)

        # --strict: fail CI on any finding
        if strict and findings:
            # ERROR / WARN findings fail; INFO alone does not.
            has_failures = any(f.severity in ("error", "warning") for f in findings)
            if has_failures:
                raise SystemExit(1)

        return None

    def _static_dirs_from_settings(self) -> list:
        """Read configured static directories without requiring Django setup."""
        from django.conf import settings
        from django.core.exceptions import ImproperlyConfigured

        try:
            if not settings.configured:
                return []
            return list(getattr(settings, "STATICFILES_DIRS", []))
        except (ImproperlyConfigured, TypeError, ValueError):
            self.stderr.write(
                "WARNING: STATICFILES_DIRS could not be read; configured stylesheets skipped."
            )
            return []

    def _run_ast_audit(self, options: dict[str, Any]) -> None:
        """Run the AST security anti-pattern scanner (#660)."""
        from djust.audit_ast import run_ast_audit
        from djust.audit_ui import write_ui_summary

        root = options.get("ast_path") or os.getcwd()
        exclude = options.get("ast_exclude") or []
        include_templates = not options.get("ast_no_templates", False)
        json_output = options.get("json_output", False)
        strict = options.get("strict", False)

        report = run_ast_audit(
            root=root,
            include_templates=include_templates,
            exclude=exclude,
            include_ui=not options.get("ast_no_ui", False),
            static_dirs=self._static_dirs_from_settings(),
        )
        cache_path, cache_error = None, None
        if report.ui_ran and not options.get("ast_no_ui_cache", False):
            cache_path, cache_error = write_ui_summary(report, root)

        if json_output:
            payload = report.to_dict()
            payload["ui_cache"] = cache_path
            payload["ui_cache_error"] = cache_error
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            self._output_ast_pretty(report, root, cache_path, cache_error)

        # Exit code mirrors --live / --permissions semantics:
        #   strict mode: any error or warning fails
        #   normal mode: only errors fail
        if strict and (report.errors or report.warnings):
            raise SystemExit(1)
        if report.errors:
            raise SystemExit(1)
        return

    def _output_ast_pretty(
        self,
        report: Any,
        root: str,
        cache_path: Optional[str] = None,
        cache_error: Optional[str] = None,
    ) -> None:
        """Pretty-print an ASTAuditReport to the terminal."""
        line = "=" * 50
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(self.style.MIGRATE_HEADING("  djust_audit --ast anti-pattern scanner"))
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(f"  Root:    {root}")
        self.stdout.write(f"  Files:   {report.files_scanned} scanned")
        for _, reason in report.files_skipped:
            if reason.startswith("UI rules failed:"):
                self.stdout.write(
                    self.style.WARNING("  WARNING: UI rules failed; UI scan incomplete.")
                )
                break
        if report.ui_ran:
            self.stdout.write(
                f"  UI rules: {sum(report.ui_templates.values())} live template(s), "
                f"{len(report.ui_stylesheets)} stylesheet(s)"
            )
        self.stdout.write("")

        errors = report.errors
        warnings_ = report.warnings
        infos = report.infos

        if errors:
            self.stdout.write(self.style.ERROR("  ERRORS:"))
            for f in errors:
                self.stdout.write(self.style.ERROR("  " + f.format_line()))
            self.stdout.write("")
        if warnings_:
            self.stdout.write(self.style.WARNING("  WARNINGS:"))
            for f in warnings_:
                self.stdout.write(self.style.WARNING("  " + f.format_line()))
            self.stdout.write("")
        if infos:
            self.stdout.write("  INFO:")
            for f in infos:
                self.stdout.write("  " + f.format_line())
            self.stdout.write("")

        if not report.findings:
            self.stdout.write(self.style.SUCCESS("  No findings — source passes all AST checks."))

        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        self.stdout.write(
            f"  Summary: {len(errors)} error(s), {len(warnings_)} warning(s), {len(infos)} info"
        )
        if cache_path:
            self.stdout.write(f"  UI summary: {cache_path}")
        elif cache_error:
            self.stdout.write(f"  UI summary not written: {cache_error}")
        self.stdout.write("")

    def _run_a11y_audit(self, options: dict[str, Any]) -> None:
        """Run the accessibility (Y0xx) audit (#1523).

        Mirrors :meth:`_run_ast_audit`: invokes :func:`check_accessibility`
        directly, branches on ``--json``, and applies the strict exit-code
        rule.

        Exit-code nuance — Y001-Y006 are *all* :class:`DjustWarning`; there
        is no error tier. So normal mode NEVER exits non-zero; ``--strict``
        exits 1 if any finding exists. This is consistent with ``--ast``,
        which also only fails on warnings under ``strict`` — accessibility
        simply has no error tier to fail on outside ``strict``.
        """
        # ``check_accessibility`` is re-exported dynamically by
        # ``djust.checks.__init__`` (setattr loop); mypy can't see it.
        from djust.checks import check_accessibility  # type: ignore[attr-defined]

        json_output = options.get("json_output", False)
        strict = options.get("strict", False)

        findings = check_accessibility(None)

        if json_output:
            self.stdout.write(json.dumps(self._a11y_findings_to_json(findings), indent=2))
        else:
            self._output_a11y_pretty(findings)

        # All Y findings are warnings — no error tier. Normal mode never
        # fails; --strict fails if any finding exists.
        if strict and findings:
            raise SystemExit(1)
        return

    def _run_a11y_rendered_audit(self, options: dict[str, Any]) -> None:
        """Run the rendered-page accessibility pass (axe-core, #3700).

        Pages come from ``--url`` (repeatable) or, when none is given, from
        the routes of the views ``--permissions`` declares, joined to
        ``--base-url``. Exit codes follow :func:`djust.audit_a11y.exit_code`:
        normal mode is warning-only, ``--strict`` fails on a serious or
        critical violation, and a page that could not be audited fails
        either way. A missing ``djust[a11y]`` extra or bad input exits 2.
        """
        from djust import audit_a11y

        json_output = options.get("json_output", False)
        strict = options.get("strict", False)
        base_url = options.get("a11y_base_url")
        notes: list[str] = []

        headers: Dict[str, str] = {}
        for line in options.get("live_headers") or []:
            if ":" not in line:
                self.stderr.write(
                    self.style.ERROR(f"--header value must be 'Name: Value' — got {line!r}")
                )
                raise SystemExit(2)
            name, _, value = line.partition(":")
            headers[name.strip()] = value.strip()

        try:
            if options.get("a11y_urls"):
                urls = audit_a11y.resolve_urls(options["a11y_urls"], base_url)
            else:
                # The rendered pass runs only with --url or --base-url.
                urls, notes = audit_a11y.urls_from_permissions_file(
                    options.get("permissions_path") or "permissions.yaml", base_url or ""
                )
                if not urls:
                    raise audit_a11y.A11yRouteError(
                        "no route without URL arguments for the declared views"
                        + "".join("\n  " + n for n in notes)
                    )
            report = audit_a11y.run_rendered_audit(urls, extra_headers=headers or None)
        except (audit_a11y.A11yRunError, audit_a11y.A11yRouteError) as exc:
            self.stderr.write(self.style.ERROR(str(exc)))
            raise SystemExit(2) from exc

        if json_output:
            payload = report.to_dict()
            payload["skipped_routes"] = notes
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            self._output_a11y_rendered_pretty(report, notes, strict)

        code = audit_a11y.exit_code(report, strict)
        if code:
            raise SystemExit(code)

    def _output_a11y_rendered_pretty(self, report: Any, notes: list[str], strict: bool) -> None:
        """Pretty-print a :class:`~djust.audit_a11y.RenderedA11yReport`."""
        from djust.audit_a11y import IMPACT_ORDER, MAX_NODES_SHOWN

        line = "=" * 50
        version = f" (axe-core {report.axe_version})" if report.axe_version else ""
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(
            self.style.MIGRATE_HEADING(f"  djust_audit --a11y rendered-page report{version}")
        )
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(f"  Pages: {len(report.pages)}")
        self.stdout.write("")
        for page in report.pages:
            self.stdout.write(self.style.MIGRATE_LABEL(f"  {page.url}"))
            if page.final_url and page.final_url != page.url:
                self.stdout.write(f"      (redirected to {page.final_url})")
            if page.error:
                self.stdout.write(self.style.ERROR(f"  [ERROR] page not audited: {page.error}"))
                continue
            if not page.violations:
                self.stdout.write(self.style.SUCCESS("  No axe-core violations."))
            for v in page.violations:
                style = self.style.ERROR if strict and v.failing else self.style.WARNING
                self.stdout.write(
                    style(
                        f"  [{v.impact or 'unknown'}] {v.rule_id}: {v.help} ({len(v.nodes)} node(s))"
                    )
                )
                for node in v.nodes[:MAX_NODES_SHOWN]:
                    self.stdout.write(f"      at {' '.join(node['target'])}")
                if len(v.nodes) > MAX_NODES_SHOWN:
                    self.stdout.write(f"      ... and {len(v.nodes) - MAX_NODES_SHOWN} more")
                if v.help_url:
                    self.stdout.write(f"      see:  {v.help_url}")
            self.stdout.write("")
        if notes:
            self.stdout.write(self.style.WARNING("  Not audited:"))
            for note in notes:
                self.stdout.write(f"      {note}")
            self.stdout.write("")

        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        counts = report.impact_counts()
        per_impact = ", ".join(
            f"{impact}: {counts[impact]}" for impact in reversed(IMPACT_ORDER) if counts[impact]
        )
        summary = f"  Summary: {len(report.violations)} violation(s)"
        if per_impact:
            summary += f" — {per_impact}"
        if report.page_errors:
            summary += f"; {len(report.page_errors)} page(s) not audited"
        self.stdout.write(summary)
        if report.failing:
            verdict = "fail" if strict else "would fail"
            self.stdout.write(
                f"  {len(report.failing)} serious/critical violation(s) {verdict} --strict."
            )
        self.stdout.write("")

    @staticmethod
    def _a11y_findings_to_json(findings: Any) -> dict[str, Any]:
        """Project a list of DjustWarning findings into a JSON-safe dict.

        A :class:`DjustWarning` is not natively JSON-serializable; pull the
        six ``_DjustCheckMixin`` attributes into plain dicts. The envelope
        ``{"a11y_findings": [...], "summary": {...}}`` mirrors the
        ``report.to_dict()`` shape of ``--ast`` / ``--live``.
        """
        items = []
        summary: Dict[str, int] = {}
        for f in findings:
            code = getattr(f, "id", "") or ""
            items.append(
                {
                    "id": code,
                    "msg": str(getattr(f, "msg", "")),
                    "hint": getattr(f, "hint", "") or "",
                    "fix_hint": getattr(f, "fix_hint", "") or "",
                    "file_path": getattr(f, "file_path", "") or "",
                    "line_number": getattr(f, "line_number", None),
                }
            )
            summary[code] = summary.get(code, 0) + 1
        summary["total"] = len(items)
        return {"a11y_findings": items, "summary": summary}

    def _output_a11y_pretty(self, findings: Any) -> None:
        """Pretty-print accessibility (Y0xx) findings to the terminal.

        Mirrors :meth:`_output_ast_pretty`. Since every Y finding is a
        warning, the output has a single "WARNINGS:" block (no "ERRORS:"
        block) — honest and intentional.
        """
        line = "=" * 50
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(self.style.MIGRATE_HEADING("  djust_audit --a11y accessibility report"))
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(f"  Findings: {len(findings)}")
        self.stdout.write("")

        if findings:
            # Group findings by stable code (Y001-Y006) for readability.
            by_code: Dict[str, list] = {}
            for f in findings:
                by_code.setdefault(getattr(f, "id", "") or "", []).append(f)

            self.stdout.write(self.style.WARNING("  WARNINGS:"))
            for code in sorted(by_code):
                for f in by_code[code]:
                    location = getattr(f, "file_path", "") or ""
                    line_no = getattr(f, "line_number", None)
                    where = f" ({location}:{line_no})" if location else ""
                    self.stdout.write(self.style.WARNING(f"  [{code}] {f.msg}{where}"))
                    hint = getattr(f, "hint", "") or ""
                    if hint:
                        self.stdout.write(f"      hint: {hint}")
                    fix_hint = getattr(f, "fix_hint", "") or ""
                    if fix_hint:
                        self.stdout.write(f"      fix:  {fix_hint}")
            self.stdout.write("")
        else:
            self.stdout.write(
                self.style.SUCCESS("  No findings — templates pass all accessibility checks.")
            )

        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        if findings:
            by_code_counts: Dict[str, int] = {}
            for f in findings:
                code = getattr(f, "id", "") or ""
                by_code_counts[code] = by_code_counts.get(code, 0) + 1
            per_code = ", ".join(f"{code}: {n}" for code, n in sorted(by_code_counts.items()))
            self.stdout.write(f"  Summary: {len(findings)} warning(s) — {per_code}")
        else:
            self.stdout.write("  Summary: 0 warning(s)")
        self.stdout.write("")

    def _run_live_audit(self, options: dict[str, Any]) -> None:
        """Run the --live runtime probe and return the command exit code."""
        from djust.audit_live import run_live_audit

        live_url = options["live_url"]
        paths = options.get("live_paths") or None
        no_ws_probe = options.get("no_websocket_probe", False)
        skip_path_probes = options.get("skip_path_probes", False)
        extra_header_lines = options.get("live_headers") or []
        json_output = options.get("json_output", False)
        strict = options.get("strict", False)

        # Parse repeatable --header 'Name: Value' args
        extra_headers: Dict[str, str] = {}
        for line in extra_header_lines:
            if ":" not in line:
                self.stderr.write(
                    self.style.ERROR(f"--header value must be 'Name: Value' — got {line!r}")
                )
                raise SystemExit(2)
            name, _, value = line.partition(":")
            extra_headers[name.strip()] = value.strip()

        report = run_live_audit(
            target=live_url,
            paths=paths,
            extra_headers=extra_headers or None,
            probe_websocket=not no_ws_probe,
            skip_path_probes=skip_path_probes,
        )

        if json_output:
            self.stdout.write(json.dumps(report.to_dict(), indent=2))
        else:
            self._output_live_pretty(report)

        # Exit code: strict mode fails on warnings too
        if strict and (report.errors or report.warnings):
            raise SystemExit(1)
        if report.errors:
            raise SystemExit(1)
        return

    def _output_live_pretty(self, report: Any) -> None:
        """Pretty-print a LiveAuditReport to the terminal."""
        line = "=" * 50
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(self.style.MIGRATE_HEADING("  djust_audit --live runtime probe"))
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(f"  Target:  {report.target}")
        self.stdout.write(f"  Pages:   {report.pages_fetched} fetched")
        self.stdout.write("")

        errors = [f for f in report.findings if f.severity == "error"]
        warnings_ = [f for f in report.findings if f.severity == "warning"]
        infos = [f for f in report.findings if f.severity == "info"]

        if errors:
            self.stdout.write(self.style.ERROR("  ERRORS:"))
            for f in errors:
                self.stdout.write(self.style.ERROR("  " + f.format_line()))
            self.stdout.write("")
        if warnings_:
            self.stdout.write(self.style.WARNING("  WARNINGS:"))
            for f in warnings_:
                self.stdout.write(self.style.WARNING("  " + f.format_line()))
            self.stdout.write("")
        if infos:
            self.stdout.write("  INFO:")
            for f in infos:
                self.stdout.write("  " + f.format_line())
            self.stdout.write("")

        if not report.findings:
            self.stdout.write(
                self.style.SUCCESS("  No findings — target passes all runtime checks.")
            )

        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        self.stdout.write(
            f"  Summary: {report.errors} error(s), "
            f"{report.warnings} warning(s), {report.infos} info"
        )
        self.stdout.write("")

    def _run_permissions_check(self, audits: list[Any], path: str) -> Any:
        """Load a permissions document and compare it against the audits."""
        from djust.permissions import PermissionsDocument, PermissionsDocumentError

        try:
            doc = PermissionsDocument.load(path)
        except (FileNotFoundError, PermissionsDocumentError) as exc:
            self.stderr.write(self.style.ERROR(f"permissions document error: {exc}"))
            raise SystemExit(2) from exc

        # Build {dotted_name: auth_info} map from the audits
        actual = {a["class"]: (a.get("auth") or {}) for a in audits}
        return doc.compare_all(actual)

    def _collect_audits(self, app_label: Optional[str], verbose: bool) -> list[Any]:
        """Discover and audit all LiveView and LiveComponent subclasses."""
        from djust._internal.render.template_bindings import django_engine
        from djust.checks.bindings import scan_owner
        from djust.checks.components import _routed_liveview_classes

        # Import the URLconf even when the caller passed --skip-checks.
        tuple(_routed_liveview_classes())
        engine = django_engine()
        cache: dict[Any, Any] = {}
        audits: list[Any] = []

        def collect(cls: type, cls_type: str, kind: str, base: type) -> None:
            audit = _audit_class(cls, cls_type, verbose, base_classes=[base])
            if engine is not None:
                report = scan_owner(cls, kind, engine, cache)
                if report.widgets:
                    audit["widgets"] = report.widgets
                if report.local_declarations:
                    audit["browser_local"] = [
                        {
                            "file": entry.file,
                            "line": entry.line,
                            "kind": entry.kind,
                            "status": "unresolved" if entry.dynamic else "literal",
                            "sinks": entry.sinks,
                            "server_events": entry.server_events,
                            "findings": entry.problems,
                        }
                        for entry in report.local_declarations
                    ]
            audits.append(audit)

        # Discover LiveViews
        from djust.live_view import LiveView

        for cls in _walk_subclasses(LiveView):
            if not _is_user_class(cls):
                continue
            if app_label and _app_label_for_class(cls) != app_label:
                continue
            collect(cls, "LiveView", "view", LiveView)

        # Discover LiveComponents
        try:
            from djust.components.base import LiveComponent

            for cls in _walk_subclasses(LiveComponent):
                if not _is_user_class(cls):
                    continue
                if app_label and _app_label_for_class(cls) != app_label:
                    continue
                collect(cls, "LiveComponent", "component", LiveComponent)
        except ImportError:
            pass  # LiveComponent not available (optional module)

        return audits

    def _output_json(self, audits: list[Any], findings: Any = None) -> None:
        """Output audit results as JSON."""
        view_count = sum(1 for a in audits if a["type"] == "LiveView")
        component_count = sum(1 for a in audits if a["type"] == "LiveComponent")
        handler_count = sum(len(a["handlers"]) for a in audits)

        unprotected = sum(1 for a in audits if not a.get("auth") and a.get("exposed_state"))

        output: dict[str, Any] = {
            "audits": audits,
            "summary": {
                "views": view_count,
                "components": component_count,
                "handlers": handler_count,
                "unprotected_with_state": unprotected,
            },
        }
        if findings:
            output["permissions_findings"] = [f.to_dict() for f in findings]
            output["summary"]["permissions_errors"] = sum(
                1 for f in findings if f.severity == "error"
            )
            output["summary"]["permissions_warnings"] = sum(
                1 for f in findings if f.severity == "warning"
            )
        self.stdout.write(json.dumps(output, indent=2))

    def _output_pretty(self, audits: list[Any], findings: Any = None) -> None:
        """Output audit results with formatted terminal display."""
        if not audits:
            self.stdout.write(self.style.SUCCESS("No LiveViews or LiveComponents found."))
            return

        # Header
        self.stdout.write("")
        line = "=" * 50
        self.stdout.write(self.style.MIGRATE_HEADING(line))
        self.stdout.write(self.style.MIGRATE_HEADING("  djust audit — Project Report"))
        self.stdout.write(self.style.MIGRATE_HEADING(line))

        # Group by app
        by_app: dict[str, list[Any]] = {}
        for audit in audits:
            app = audit["class"].split(".")[0]
            by_app.setdefault(app, []).append(audit)

        total_views = 0
        total_components = 0
        total_handlers = 0

        for app_name in sorted(by_app.keys()):
            app_audits = by_app[app_name]
            views = [a for a in app_audits if a["type"] == "LiveView"]
            components = [a for a in app_audits if a["type"] == "LiveComponent"]
            total_views += len(views)
            total_components += len(components)

            parts = []
            if views:
                parts.append("%d view%s" % (len(views), "s" if len(views) != 1 else ""))
            if components:
                parts.append(
                    "%d component%s" % (len(components), "s" if len(components) != 1 else "")
                )

            self.stdout.write("")
            self.stdout.write(
                self.style.MIGRATE_LABEL("App: %s (%s)" % (app_name, ", ".join(parts)))
            )
            self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))

            for audit in app_audits:
                self.stdout.write("")
                self.stdout.write(
                    "  %s: %s"
                    % (
                        self.style.HTTP_INFO(audit["type"]),
                        self.style.SUCCESS(audit["class"]),
                    )
                )
                self.stdout.write("    Template:   %s" % audit["template"])
                for widget in audit.get("widgets", ()):
                    actions = ", ".join(
                        "%s → %s" % (action, handler or "(unresolved)")
                        for action, handler in widget["actions"].items()
                    )
                    self.stdout.write(
                        "    Widget:     %s (%s) at %s:%d%s"
                        % (
                            widget["widget"] or "(unresolved)",
                            widget["status"],
                            widget["file"],
                            widget["line"],
                            " · " + actions if actions else "",
                        )
                    )
                    for finding in widget["findings"]:
                        self.stdout.write("                %s" % finding)
                for entry in audit.get("browser_local", ()):
                    details = entry["sinks"] + entry["server_events"]
                    if entry["findings"]:
                        details += entry["findings"]
                    self.stdout.write(
                        "    Browser local: %s:%d %s (%s)%s"
                        % (
                            entry["file"],
                            entry["line"],
                            entry["kind"],
                            entry["status"],
                            " · " + ", ".join(details) if details else "",
                        )
                    )

                # Auth info
                auth = audit.get("auth", {})
                if auth:
                    parts = []
                    if auth.get("login_required"):
                        parts.append("login_required")
                    if auth.get("permission_required"):
                        perms = auth["permission_required"]
                        parts.append("permission: %s" % ", ".join(perms))
                    for group in auth.get("permission_required_any") or ():
                        parts.append("permission: any of %s" % " | ".join(group))
                    if auth.get("custom_check"):
                        parts.append("custom check_permissions()")
                    if auth.get("dispatch_mixin"):
                        parts.append("dispatch-based mixin")
                    self.stdout.write("    Auth:       %s" % ", ".join(parts))
                else:
                    # Warn if view exposes state without auth
                    exposed = audit.get("exposed_state", {})
                    if exposed:
                        self.stdout.write(
                            "    Auth:       %s"
                            % self.style.WARNING("(none)  \u26a0 exposes state without auth")
                        )
                    else:
                        self.stdout.write("    Auth:       (none)")

                if audit["mixins"]:
                    self.stdout.write("    Mixins:     %s" % ", ".join(audit["mixins"]))
                else:
                    self.stdout.write("    Mixins:     (none)")

                if "query_budget" in audit:
                    self.stdout.write("    Query budget: %s" % _describe_query_budget(audit))

                # Config flags
                config = audit["config"]
                if config.get("tick_every"):
                    self.stdout.write("    Tick:       every %ss" % config["tick_every"])
                if config.get("temporary_assigns"):
                    self.stdout.write(
                        "    Temp assigns: %s"
                        % ", ".join(str(t) for t in config["temporary_assigns"])
                    )

                # Exposed state
                exposed = audit.get("exposed_state", {})
                template_vars = audit.get("template_vars", {}) or {}
                if exposed:
                    self.stdout.write("    Exposed state:")
                    for attr_name in sorted(exposed.keys()):
                        info = exposed[attr_name]
                        source = info["source"]
                        sub_paths = template_vars.get(attr_name, [])
                        if sub_paths:
                            self.stdout.write(
                                "      %-24s (%s)  %s %s"
                                % (
                                    attr_name,
                                    source,
                                    self.style.NOTICE("→"),
                                    ", ".join(sub_paths),
                                )
                            )
                        else:
                            self.stdout.write("      %-24s (%s)" % (attr_name, source))
                else:
                    self.stdout.write("    Exposed state: (none)")

                # Handlers
                handlers = audit["handlers"]
                if handlers:
                    self.stdout.write("    Handlers:")
                    for h in handlers:
                        total_handlers += 1
                        sig = "%s(%s)" % (h["name"], h["params"])
                        dec_str = "  ".join(h["decorators"])
                        if dec_str:
                            self.stdout.write(
                                "      %s %-40s %s"
                                % (
                                    self.style.WARNING("*"),
                                    sig,
                                    self.style.NOTICE(dec_str),
                                )
                            )
                        else:
                            self.stdout.write("      %s %s" % (self.style.WARNING("*"), sig))
                        if h.get("description"):
                            # Show only the first line of multi-line docstrings
                            desc = h["description"].strip().split("\n")[0]
                            self.stdout.write("        %s" % desc)
                else:
                    self.stdout.write("    Handlers:   (none)")

        # Permissions findings (#657)
        if findings:
            self.stdout.write("")
            self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
            self.stdout.write(self.style.MIGRATE_HEADING("  Permissions document findings"))
            self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
            errors = [f for f in findings if f.severity == "error"]
            warnings = [f for f in findings if f.severity == "warning"]
            infos = [f for f in findings if f.severity == "info"]
            for f in errors:
                self.stdout.write(self.style.ERROR(f.format_line()))
            for f in warnings:
                self.stdout.write(self.style.WARNING(f.format_line()))
            for f in infos:
                self.stdout.write(f.format_line())
            self.stdout.write("")
            self.stdout.write(
                "  %d error%s, %d warning%s, %d info"
                % (
                    len(errors),
                    "s" if len(errors) != 1 else "",
                    len(warnings),
                    "s" if len(warnings) != 1 else "",
                    len(infos),
                )
            )

        # API-exposed handlers (ADR-008)
        self._output_api_exposed_section()

        # Summary
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        self.stdout.write(
            "  Summary: %d view%s, %d component%s, %d handler%s"
            % (
                total_views,
                "s" if total_views != 1 else "",
                total_components,
                "s" if total_components != 1 else "",
                total_handlers,
                "s" if total_handlers != 1 else "",
            )
        )
        self.stdout.write("")

    def _output_api_exposed_section(self) -> None:
        """List every ``@event_handler(expose_api=True)`` handler (ADR-008).

        Flags any exposed handler that is NOT also guarded by
        ``@permission_required`` — an exposed handler without explicit
        permissions is treated like ``@csrf_exempt`` and should be reviewed.
        """
        try:
            from djust.api.registry import iter_exposed_handlers
        except ImportError:
            return
        try:
            exposed = list(iter_exposed_handlers())
        except Exception:
            return
        if not exposed:
            return
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        self.stdout.write(self.style.MIGRATE_HEADING("  HTTP API exposed handlers (ADR-008)"))
        self.stdout.write(self.style.MIGRATE_HEADING("-" * 50))
        missing_perms = []
        for slug, view_cls, handler_name, handler in exposed:
            meta = getattr(handler, "_djust_decorators", {}) or {}
            has_perm = "permission_required" in meta
            marker = self.style.SUCCESS("✓") if has_perm else self.style.WARNING("⚠")
            self.stdout.write(
                "  %s POST /djust/api/%s/%s/  (%s.%s)"
                % (marker, slug, handler_name, view_cls.__name__, handler_name)
            )
            if not has_perm:
                missing_perms.append((slug, view_cls.__name__, handler_name))
        if missing_perms:
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "  ⚠  %d exposed handler%s without @permission_required:"
                    % (
                        len(missing_perms),
                        "s" if len(missing_perms) != 1 else "",
                    )
                )
            )
            for slug, cls_name, handler_name in missing_perms:
                self.stdout.write("      - %s.%s (slug: %s)" % (cls_name, handler_name, slug))
            self.stdout.write("  Review each site. Treat ``expose_api=True`` like @csrf_exempt —")
            self.stdout.write("  a public endpoint without explicit permissions is easy to leak.")
