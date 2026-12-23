"""djust system checks — security checks (S0xx).

Mostly AST-based (S001-S003, S008, S009, S012); S011 is a template-source
scan (inline-script / CSP); S013 inspects the imported ADR-035 edit views. Split from the former monolithic ``checks.py``
(#1822). Note: S012 was reallocated from a duplicate S004 (#2070) --
configuration.py's "DEBUG=True with non-localhost ALLOWED_HOSTS" check kept
S004; this module's "LiveView gates auth via dispatch()" check moved to
S012.
"""

import ast
import inspect
import logging
import os
import re
from collections.abc import Iterator
from typing import Any, Optional, Union

from django.core.checks import CheckMessage, register

import djust.checks as _root
from djust.checks.utils import (
    DjustError,
    DjustWarning,
    LineCounter,
    _blank_template_comments,
    _get_template_dirs,
    _has_noqa,
    _is_check_suppressed,
    _iter_python_files,
    _iter_template_files,
    _parse_python_file,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Security checks (S0xx) -- AST-based
# ---------------------------------------------------------------------------


@register("djust")
def check_security(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """AST-based security checks on project Python files."""
    errors: list[CheckMessage] = []
    app_dirs = _root._get_project_app_dirs()  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)
    if not app_dirs:
        return errors

    # S012 (inspect-based) -- a LiveView defined in the project whose access
    # control only the HTTP request runs, and which the runtime therefore
    # refuses on live transports (check_view_auth step 5) until it declares
    # djust auth that covers it: a custom AccessMixin subclass's dispatch(),
    # an override, method decorator or URLconf wrapper that checks the user
    # and denies (and, where this line refuses them, unknown decorators and
    # wrappers). Same predicate as the runtime (djust.auth.core), so the two
    # cannot disagree. Code the runtime replays (Django's auth decorators and
    # wrappers) is not reported; code it neither refuses nor runs (an
    # override that only reads the user, an unknown decorator this line does
    # not refuse) is a djust.V013 warning, as is a refused view that an
    # installed package defines.
    s012_messages, s012_analysed = _http_only_access_messages(app_dirs)
    if not _is_check_suppressed("djust.S012"):
        for msg, kwargs in s012_messages:
            errors.append(DjustError(msg, id="djust.S012", **kwargs))

    for filepath in _iter_python_files(app_dirs):
        tree, source_lines = _parse_python_file(filepath)
        if tree is None:
            continue

        relpath = os.path.relpath(filepath)
        # #3093: what each imported name binds to, so S009 judges a decorator
        # by its target rather than its local spelling.
        from djust.checks._ast_bindings import import_bindings

        bindings = import_bindings(tree)

        for node in ast.walk(tree):
            # S001 -- mark_safe(f'...') with interpolated values
            if isinstance(node, ast.Call):
                func = node.func
                func_name = None
                if isinstance(func, ast.Name):
                    func_name = func.id
                elif isinstance(func, ast.Attribute):
                    func_name = func.attr

                if func_name == "mark_safe" and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.JoinedStr) and not _has_noqa(
                        source_lines, node.lineno, "S001"
                    ):
                        errors.append(
                            DjustError(
                                "%s:%d -- mark_safe() with f-string is a XSS risk."
                                % (relpath, node.lineno),
                                hint="Use format_html() instead of mark_safe(f'...').",
                                id="djust.S001",
                                fix_hint=(
                                    "Replace `mark_safe(f'...')` with `format_html()` "
                                    "at line %d in `%s`." % (node.lineno, relpath)
                                ),
                                file_path=filepath,
                                line_number=node.lineno,
                            )
                        )

            # S002 -- @csrf_exempt without justification comment
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for deco in node.decorator_list:
                    deco_name = None
                    if isinstance(deco, ast.Name):
                        deco_name = deco.id
                    elif isinstance(deco, ast.Attribute):
                        deco_name = deco.attr
                    if deco_name == "csrf_exempt":
                        # Check for a comment/docstring justification
                        has_justification = False
                        if (
                            node.body
                            and isinstance(node.body[0], ast.Expr)
                            and isinstance(node.body[0].value, ast.Constant)
                        ):
                            doc = node.body[0].value.value
                            if isinstance(doc, str) and "csrf" in doc.lower():
                                has_justification = True
                        if not has_justification and not _has_noqa(
                            source_lines, deco.lineno, "S002"
                        ):
                            errors.append(
                                DjustWarning(
                                    "%s:%d -- @csrf_exempt without justification."
                                    % (relpath, node.lineno),
                                    hint="Add a docstring explaining why CSRF protection is disabled.",
                                    id="djust.S002",
                                    fix_hint=(
                                        "Add a docstring mentioning 'csrf' to function "
                                        "`%s` at line %d in `%s`."
                                        % (node.name, node.lineno, relpath)
                                    ),
                                    file_path=filepath,
                                    line_number=node.lineno,
                                )
                            )

            # S003 -- bare except: pass
            if isinstance(node, ast.ExceptHandler):
                if node.type is None:  # bare except
                    if (
                        len(node.body) == 1
                        and isinstance(node.body[0], ast.Pass)
                        and not _has_noqa(source_lines, node.lineno, "S003")
                    ):
                        errors.append(
                            DjustWarning(
                                "%s:%d -- bare 'except: pass' swallows all exceptions."
                                % (relpath, node.lineno),
                                hint="Catch a specific exception and log it, or re-raise.",
                                id="djust.S003",
                                fix_hint=(
                                    "Replace bare `except: pass` with a specific exception "
                                    "type (e.g., `except Exception:`) and add logging, "
                                    "at line %d in `%s`." % (node.lineno, relpath)
                                ),
                                file_path=filepath,
                                line_number=node.lineno,
                            )
                        )

            # S012 (#2070 -- reallocated from a duplicate djust.S004; this
            # check originally shipped as S004 in PR #154/finding #14, which
            # collided with configuration.py's pre-existing "DEBUG=True with
            # non-localhost ALLOWED_HOSTS" S004) -- LiveView subclass whose
            # authorization is applied via @method_decorator(<auth>,
            # name="dispatch"). The WS/SSE mount path authorizes through
            # check_view_auth (not dispatch()). check_view_auth replays
            # Django's own auth decorators and mixins and refuses other gates;
            # the inspect-based S012 at the top of this function reports the
            # refused views it can import, and this source scan covers the rest
            # (a decorator other than Django's four, or a dispatch() that
            # checks the user and denies). See finding #14.
            if isinstance(node, ast.ClassDef) and _is_liveview_subclass(node):
                # The source scan reports only classes the inspect-based S012
                # above did not analyse (not imported when checks run), so a
                # view is never reported twice, and skips what the runtime
                # replays: Django's own login_required / staff_member_required
                # / user_passes_test / permission_required on dispatch().
                s012_ast = (os.path.realpath(filepath), node.name) not in s012_analysed
                for deco in node.decorator_list if s012_ast else ():
                    if _is_dispatch_auth_method_decorator(
                        deco, include_replayed=False
                    ) and not _has_noqa(source_lines, deco.lineno, "S012"):
                        errors.append(
                            DjustError(
                                "%s:%d -- LiveView %r gates auth via "
                                "@method_decorator(..., name='dispatch'); dispatch() "
                                "runs only on the HTTP request, so the rule is not "
                                "declared where every transport reads it."
                                % (relpath, node.lineno, node.name),
                                hint=(
                                    "LiveView authorization must use djust's "
                                    "login_required / permission_required class "
                                    "attributes or a check_permissions() method "
                                    "(honored on every transport), or a Django "
                                    "auth mixin (LoginRequiredMixin / "
                                    "PermissionRequiredMixin / UserPassesTestMixin, "
                                    "replayed as-is). Django's own login_required / "
                                    "staff_member_required / user_passes_test / "
                                    "permission_required are replayed on live "
                                    "transports; any other decorator on dispatch() "
                                    "is HTTP-only."
                                ),
                                id="djust.S012",
                                fix_hint=(
                                    "On `%s` (line %d in `%s`), replace the "
                                    "@method_decorator(..., name='dispatch') with "
                                    "`login_required = True` / "
                                    "`permission_required = ...` / a "
                                    "`check_permissions(self, request)` method, or "
                                    "subclass a Django auth mixin."
                                    % (node.name, node.lineno, relpath)
                                ),
                                file_path=filepath,
                                line_number=node.lineno,
                            )
                        )

                # Also flag an overridden ``def dispatch`` that performs auth
                # itself (e.g. ``if not request.user.is_authenticated: raise
                # PermissionDenied``). check_view_auth never calls dispatch(),
                # so such auth is HTTP-only too. Only a dispatch() that checks
                # the user and denies (raises, redirects, returns an error
                # response) is reported; one that only reads the user is not
                # refused at runtime either.
                auth_dispatch = _liveview_dispatch_gate(node) if s012_ast else None
                if auth_dispatch is not None and not _has_noqa(
                    source_lines, auth_dispatch.lineno, "S012"
                ):
                    errors.append(
                        DjustError(
                            "%s:%d -- LiveView %r overrides dispatch() with an "
                            "access check; dispatch() runs only on the HTTP request, "
                            "so live mounts of the view are refused until the rule "
                            "is declared." % (relpath, auth_dispatch.lineno, node.name),
                            hint=(
                                "LiveView authorization must use djust's "
                                "login_required / permission_required class "
                                "attributes or a check_permissions() method "
                                "(honored on every transport), or a Django auth "
                                "mixin (LoginRequiredMixin / PermissionRequiredMixin "
                                "/ UserPassesTestMixin, replayed as-is). Auth inside an "
                                "overridden dispatch() is HTTP-only; when it refuses "
                                "the user, live mounts of the view are refused until "
                                "the rule is declared."
                            ),
                            id="djust.S012",
                            fix_hint=(
                                "On `%s` (line %d in `%s`), move the dispatch() auth "
                                "into `login_required` / `permission_required` / a "
                                "`check_permissions(self, request)` method, or "
                                "subclass a Django auth mixin."
                                % (node.name, auth_dispatch.lineno, relpath)
                            ),
                            file_path=filepath,
                            line_number=auth_dispatch.lineno,
                        )
                    )

                # S009 (#1854) -- a LiveView that declares VIEW-level auth
                # but exposes PUBLIC @event_handler methods with NO per-handler
                # gate. A user who passes the view's mount-time auth could call
                # a sensitive handler that needed finer (per-action)
                # authorization. Conservative by design: only fires when the
                # view *clearly* has view-auth AND a public, mutating-looking
                # handler with no gate (no @permission_required on the handler,
                # no class-level check_permissions/has_object_permission).
                if not _is_check_suppressed("djust.S009"):
                    for handler in _ungated_event_handlers(node, bindings):
                        # Honor a "noqa S009" comment on the def line OR any of
                        # the handler's decorator lines (the author may annotate
                        # the @event_handler line rather than the def).
                        noqa_lines = [handler.lineno] + [d.lineno for d in handler.decorator_list]
                        if any(_has_noqa(source_lines, ln, "S009") for ln in noqa_lines):
                            continue
                        errors.append(
                            DjustWarning(
                                "%s:%d -- LiveView %r declares view-level auth "
                                "but exposes the public @event_handler %r with "
                                "no per-handler authorization gate. A user who "
                                "passes the view's mount auth can call this "
                                "handler." % (relpath, handler.lineno, node.name, handler.name),
                                hint=(
                                    "View-level auth (login_required / "
                                    "permission_required / a Django auth mixin) "
                                    "only gates the mount; it does NOT gate "
                                    "individual events. If this handler needs "
                                    "finer authorization, add "
                                    "@permission_required(...) to it (or a "
                                    "check_permissions() override that inspects "
                                    "the event), or rename it with a leading "
                                    "underscore if it is not meant to be a "
                                    "client-callable handler. If the view-level "
                                    "auth is sufficient for every handler, "
                                    "suppress via DJUST_CONFIG "
                                    "{'suppress_checks': ['S009']} or a "
                                    "`# noqa: S009` on the handler."
                                ),
                                id="djust.S009",
                                fix_hint=(
                                    "Add @permission_required('app.perm') above "
                                    "@event_handler on `%s` (line %d in `%s`), "
                                    "or rename it `_%s` if it is not a "
                                    "client-callable event handler."
                                    % (handler.name, handler.lineno, relpath, handler.name)
                                ),
                                file_path=filepath,
                                line_number=handler.lineno,
                            )
                        )

    return errors


# ---------------------------------------------------------------------------
# S008 (#15) -- upload `client_name` interpolated into a storage path/key.
#
# `UploadEntry.client_name` is the RAW, attacker-controlled original filename.
# Using it directly in a storage destination is a path / object-key injection
# sink (CWE-22 / CWE-73): `../../../etc/x` raises SuspiciousFileOperation on
# FileSystemStorage (DoS) and is a *valid* key on object stores (overwrite /
# mis-place). The safe accessor is `entry.safe_client_name`.
#
# This is a Python-AST check (S007 is the TEMPLATE-side sibling for the
# `{{ ...client_name|safe }}` stored-XSS sink). It is deliberately PRECISE to
# keep false positives near zero: it only flags `client_name` (NOT
# `safe_client_name`) attribute access that lands as an argument to a
# `<...>.save(...)` call (Django storage) or an `os.path.join(...)` call —
# the two canonical path/key-construction sinks. Plain display interpolation
# (`f'Uploaded: {entry.client_name}'`) is NOT flagged.
# ---------------------------------------------------------------------------

# Call-func attribute names treated as path/key-construction sinks.
_PATH_SINK_ATTRS = frozenset({"save"})  # default_storage.save / storage.save


def _is_raw_client_name_attr(node: "ast.AST") -> bool:
    """True if *node* is an attribute access of ``.client_name`` (not ``safe_*``)."""
    return isinstance(node, ast.Attribute) and node.attr == "client_name"


def _joinedstr_has_raw_client_name(node: "ast.AST") -> bool:
    """True if an f-string interpolates ``<expr>.client_name`` anywhere."""
    if not isinstance(node, ast.JoinedStr):
        return False
    for value in node.values:
        if isinstance(value, ast.FormattedValue):
            for sub in ast.walk(value.value):
                if _is_raw_client_name_attr(sub):
                    return True
    return False


def _arg_uses_raw_client_name(arg: "ast.AST") -> bool:
    """True if *arg* is (or interpolates) a raw ``.client_name``."""
    if _is_raw_client_name_attr(arg):
        return True
    if _joinedstr_has_raw_client_name(arg):
        return True
    # String concatenation: 'avatars/' + entry.client_name
    if isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add):
        return any(_is_raw_client_name_attr(s) for s in ast.walk(arg))
    return False


def _is_os_path_join(func: "ast.AST") -> bool:
    """True if *func* is ``os.path.join`` (or ``path.join`` / a bare ``join``)."""
    return isinstance(func, ast.Attribute) and func.attr == "join"


def _scan_client_name_path_sink(
    tree: ast.AST,
    source_lines: list[str],
    relpath: str,
) -> list[DjustWarning]:
    """Return DjustWarnings for raw ``client_name`` used in a path/key sink.

    Extracted as a standalone, side-effect-free function so it can be unit
    tested directly against a synthetic AST (empirical-canary discipline, #1459).
    """
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # Sink 1: <...>.save(<arg>, ...) where save is a storage save.
        is_save_sink = isinstance(func, ast.Attribute) and func.attr in _PATH_SINK_ATTRS
        # Sink 2: os.path.join(..., <arg>) / path.join(...).
        is_join_sink = _is_os_path_join(func)
        if not (is_save_sink or is_join_sink):
            continue
        flagged = any(_arg_uses_raw_client_name(a) for a in node.args)
        if not flagged:
            continue
        if _has_noqa(source_lines, node.lineno, "S008"):
            continue
        findings.append(
            DjustWarning(
                "%s:%d -- upload `client_name` used in a storage path/key. "
                "`client_name` is the raw attacker-controlled original filename "
                "(path/object-key injection: CWE-22 / CWE-73)." % (relpath, node.lineno),
                hint=(
                    "Use `entry.safe_client_name` (basename-only, "
                    "traversal-neutralised) for the path/key; keep `client_name` "
                    "only for display (auto-escaped). Suppress with "
                    "DJUST_CONFIG = {'suppress_checks': ['S008']} if the value is "
                    "pre-sanitised."
                ),
                id="djust.S008",
                fix_hint=(
                    "Replace `client_name` with `safe_client_name` in the storage "
                    "path at line %d in `%s`." % (node.lineno, relpath)
                ),
                line_number=node.lineno,
            )
        )
    return findings


@register("djust")
def check_upload_client_name_path_sink(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """S008 -- raw upload ``client_name`` interpolated into a storage path/key."""
    errors: list[CheckMessage] = []
    if _is_check_suppressed("djust.S008"):
        return errors
    app_dirs = _root._get_project_app_dirs()  # type: ignore[attr-defined]  # _root.* is dynamic re-export (patch-by-path; #1822 split)
    if not app_dirs:
        return errors

    for filepath in _iter_python_files(app_dirs):
        tree, source_lines = _parse_python_file(filepath)
        if tree is None:
            continue
        relpath = os.path.relpath(filepath)
        for finding in _scan_client_name_path_sink(tree, source_lines, relpath):
            finding.file_path = filepath
            errors.append(finding)

    return errors


_S012_DECLARE_HINT = (
    "Declare the view's access rule where every transport enforces it: "
    "`permission_required = ...` or a `check_permissions(self, request)` "
    "method (return True from it for a view that is public); "
    "`login_required = True` covers a check only when that check is "
    "`is_authenticated` / `is_anonymous` alone. Django's login_required / "
    "staff_member_required / user_passes_test / permission_required (applied "
    "with @method_decorator, wrapped around as_view() in the URLconf, or "
    "inside another package's decorator built on user_passes_test) and its "
    "LoginRequiredMixin / PermissionRequiredMixin / UserPassesTestMixin are "
    "replayed on live transports; other access checks in "
    "setup()/dispatch()/get()/post() and URLconf wrappers are not."
)


def _in_app_dirs(path: str, app_dirs: list[str]) -> bool:
    """Whether ``path`` is under one of the project's ``app_dirs``."""
    if not path:
        return False
    real = os.path.realpath(path)
    for root in (os.path.realpath(d) for d in app_dirs):
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:  # different drives
            continue
    return False


def _http_only_access_messages(
    app_dirs: list[str],
) -> tuple[list[tuple[str, dict[str, Any]]], set[tuple[str, str]]]:
    """(message, DjustError kwargs) for djust.S012, and the (file, class name)
    pairs analysed. ``check_security`` emits the messages (one function per
    check id) and skips the analysed classes in its source scan.

    Considers URL-routed views and imported subclasses defined under one of
    ``app_dirs`` (the project's own code), skipping djust's own production
    classes and ``abstract = True`` bases. A refused view defined outside the
    project (an installed package) is left to djust.V013's warning: the
    project cannot edit it.
    """
    try:
        from djust.live_view import LiveView
    except ImportError:
        return [], set()
    from djust.auth.core import is_framework_module, live_auth_refused_findings
    from djust.checks.utils import _walk_subclasses

    # File first, line only for a class that is analysed AND refused:
    # getsourcelines() reads and parses the class's whole module, and this
    # loop sees every imported LiveView subclass — under the test suite a
    # worker holds thousands, nearly all outside app_dirs. Looking the line up
    # for each of them was ~95% of check_security's time there.
    def _file(obj: Any) -> str:
        try:
            return inspect.getfile(obj)
        except (OSError, TypeError):
            return ""  # Source introspection may fail for built-in or C-extension objects

    def _line(obj: Any) -> Optional[int]:
        try:
            return inspect.getsourcelines(obj)[1]
        except (OSError, TypeError):
            return None

    try:
        routed = {view_cls for _route, _callback, view_cls in _routed_liveview_callbacks()}
    except Exception:  # noqa: BLE001 — a broken URLconf is reported by Django's own check
        routed = set()

    errors: list[tuple[str, dict[str, Any]]] = []
    analysed: set[tuple[str, str]] = set()
    for cls in sorted(
        routed | set(_walk_subclasses(LiveView)),
        key=lambda c: (getattr(c, "__module__", ""), getattr(c, "__qualname__", "")),
    ):
        if (
            is_framework_module(getattr(cls, "__module__", "") or "")
            or cls.__dict__.get("abstract") is True
        ):
            continue
        cls_file = _file(cls)
        if not _in_app_dirs(cls_file, app_dirs):
            continue
        analysed.add((os.path.realpath(cls_file), cls.__name__))
        refused = live_auth_refused_findings(cls)
        if not refused:
            continue
        refusals = [f.label for f in refused]
        label = "%s.%s" % (cls.__module__, cls.__qualname__)
        if any(f.beyond_login for f in refused):
            declare = "`permission_required` / `check_permissions(self, request)`"
        else:
            declare = (
                "`login_required = True` (the check is login-only) / "
                "`permission_required` / `check_permissions(self, request)`"
            )
        errors.append(
            (
                "%s: this access control runs only on the HTTP request: %s. The "
                "WebSocket/SSE mount, events (including the HTTP POST event "
                "fallback) and embedded renders refuse this view until it "
                "declares djust auth that covers it." % (label, "; ".join(refusals)),
                {
                    "hint": _S012_DECLARE_HINT,
                    "fix_hint": (
                        "On `%s`, express the check from %s as %s."
                        % (cls.__qualname__, "; ".join(refusals), declare)
                    ),
                    "file_path": cls_file,
                    "line_number": _line(cls),
                },
            )
        )
    return errors, analysed


def _routed_liveview_callbacks() -> Iterator[tuple[str, Any, type]]:
    """(route, callback, LiveView class) for every URL pattern routing a
    LiveView (the runtime reads the same routes; see djust.auth.core)."""
    from djust.auth.core import routed_liveview_callbacks

    yield from routed_liveview_callbacks()


_AUTH_REFERENCE_NAMES = frozenset(
    {
        "PermissionDenied",
        "is_authenticated",
        "is_staff",
        "is_superuser",
        "has_perm",
        "has_perms",
        "HttpResponseForbidden",
        "redirect_to_login",
        "login_required",
        "permission_required",
        "check_permissions",
    }
)


def _liveview_auth_dispatch_method(
    node: "ast.ClassDef",
) -> Union[ast.FunctionDef, ast.AsyncFunctionDef, None]:
    """Return the overridden ``dispatch`` method node if it performs auth.

    Heuristic: the class defines ``def dispatch``/``async def dispatch`` whose
    body references an auth-ish name (``PermissionDenied``, ``is_authenticated``,
    ``has_perm``, ``HttpResponseForbidden``, …). Returns the FunctionDef node
    (for line reporting) or ``None``. Avoids flagging a benign dispatch override
    that does no authorization.
    """
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "dispatch":
            for sub in ast.walk(item):
                ref = None
                if isinstance(sub, ast.Name):
                    ref = sub.id
                elif isinstance(sub, ast.Attribute):
                    ref = sub.attr
                if ref in _AUTH_REFERENCE_NAMES:
                    return item
    return None


def _is_liveview_subclass(node: "ast.ClassDef") -> bool:
    """Heuristic: does this ClassDef directly list a ``*LiveView`` base?

    AST can't resolve cross-module inheritance, so this matches on the base
    name (``LiveView`` or a ``X.LiveView`` attribute). Sufficient for the
    common ``class FooView(LiveView)`` / ``class FooView(SomeMixin, LiveView)``
    shapes the S012 warning targets (reallocated from a duplicate S004,
    #2070).
    """
    for base in node.bases:
        name = None
        if isinstance(base, ast.Name):
            name = base.id
        elif isinstance(base, ast.Attribute):
            name = base.attr
        if name and name.endswith("LiveView"):
            return True
    return False


_AUTH_DECORATOR_NAMES = frozenset(
    {
        "login_required",
        "permission_required",
        "user_passes_test",
        "staff_member_required",
        "active_account_required",
    }
)


#: Django's auth decorators the runtime replays on live transports.
_REPLAYED_DECORATOR_NAMES = frozenset(
    {"login_required", "permission_required", "user_passes_test", "staff_member_required"}
)

#: How a dispatch() override denies once it has checked the user.
_DISPATCH_DENIAL_NAMES = frozenset(
    {
        "PermissionDenied",
        "HttpResponseForbidden",
        "redirect_to_login",
        "handle_no_permission",
        "redirect",
        "HttpResponseRedirect",
        "HttpResponsePermanentRedirect",
        "Http404",
        "HttpResponseNotFound",
    }
)


def _liveview_dispatch_gate(
    node: "ast.ClassDef",
) -> Union[ast.FunctionDef, ast.AsyncFunctionDef, None]:
    """The ``dispatch`` override whose body checks the user and denies.

    Like :func:`_liveview_auth_dispatch_method`, but reads only the body (a
    decorator on ``def dispatch`` is not the override's own check) and needs
    a denial: a ``raise``, or a name from ``_DISPATCH_DENIAL_NAMES``.
    """
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "dispatch":
            refs: set[str] = set()
            raises = False
            for stmt in item.body:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Raise):
                        raises = True
                    elif isinstance(sub, ast.Name):
                        refs.add(sub.id)
                    elif isinstance(sub, ast.Attribute):
                        refs.add(sub.attr)
            if refs & _AUTH_REFERENCE_NAMES and (raises or refs & _DISPATCH_DENIAL_NAMES):
                return item
    return None


def _is_dispatch_auth_method_decorator(deco: ast.expr, *, include_replayed: bool = True) -> bool:
    """True if ``deco`` is ``@method_decorator(<auth-decorator>, name="dispatch")``.

    ``include_replayed=False`` leaves out Django's own decorators that the
    runtime replays on live transports (djust.S012 does not report them).
    """
    if not isinstance(deco, ast.Call):
        return False
    fn = deco.func
    fn_name = (
        fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
    )
    if fn_name != "method_decorator":
        return False
    # Must target dispatch: name="dispatch" kwarg, or "dispatch" as 2nd positional.
    targets_dispatch = any(
        kw.arg == "name" and isinstance(kw.value, ast.Constant) and kw.value.value == "dispatch"
        for kw in deco.keywords
    ) or (
        len(deco.args) >= 2
        and isinstance(deco.args[1], ast.Constant)
        and deco.args[1].value == "dispatch"
    )
    if not targets_dispatch or not deco.args:
        return False
    # First positional arg is the wrapped decorator: a Name (login_required) or
    # a Call (permission_required("x"), user_passes_test(fn), ...).
    inner = deco.args[0]
    inner_name = None
    if isinstance(inner, ast.Name):
        inner_name = inner.id
    elif isinstance(inner, ast.Call):
        ifn = inner.func
        inner_name = (
            ifn.id
            if isinstance(ifn, ast.Name)
            else (ifn.attr if isinstance(ifn, ast.Attribute) else None)
        )
    elif isinstance(inner, ast.Attribute):
        inner_name = inner.attr
    if not include_replayed and inner_name in _REPLAYED_DECORATOR_NAMES:
        return False
    return inner_name in _AUTH_DECORATOR_NAMES


# ---------------------------------------------------------------------------
# S009 (#1854) -- event-handler-needs-auth
# ---------------------------------------------------------------------------
#
# A LiveView that gates its *mount* (view-level auth) but exposes public
# @event_handler methods with no per-handler authorization gate. The view-auth
# only runs once at mount; individual events are dispatched afterwards without
# re-checking unless the handler itself carries @permission_required (which
# ``djust.auth.check_handler_permission`` enforces). So a user who passes the
# mount gate can call any public handler. S009 is conservative: it fires only
# when the class CLEARLY declares view-auth AND has a public, mutating-looking
# handler with no gate.

# Django auth mixins (AccessMixin family) that, in a LiveView's bases, signal
# view-level authorization.
_AUTH_MIXIN_BASE_NAMES = frozenset(
    {
        "AccessMixin",
        "LoginRequiredMixin",
        "PermissionRequiredMixin",
        "UserPassesTestMixin",
        # djust's own auth mixins (python/djust/auth.py)
        "LiveViewLoginRequiredMixin",
        "LiveViewPermissionRequiredMixin",
        "LiveViewUserPassesTestMixin",
    }
)

# Method names that, when overridden on the view, implement a PER-EVENT
# authorization gate (so S009 should NOT fire — the view gates events itself).
_EVENT_GATE_METHOD_NAMES = frozenset({"check_handler_permission", "check_event_permission"})

# Heuristic: a public handler is "sensitive"/"mutating-looking" unless its name
# is clearly a read-only accessor. We stay conservative — better to under-fire
# than to train developers to blanket-suppress. A handler is exempt (treated as
# read-only) when its name starts with one of these verbs.
_READ_ONLY_HANDLER_PREFIXES = (
    "get_",
    "load_",
    "fetch_",
    "list_",
    "show_",
    "view_",
    "search_",
    "filter_",
    "render_",
    "display_",
    "refresh_",
)


def _decorator_callable_name(deco: ast.expr) -> Optional[str]:
    """Return the simple callable name of a decorator node (Name/Call/Attribute)."""
    target = deco.func if isinstance(deco, ast.Call) else deco
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _is_event_handler_decorator(deco: ast.expr) -> bool:
    """True if ``deco`` is ``@event_handler`` / ``@event_handler(...)`` / ``@action(...)``."""
    return _decorator_callable_name(deco) in ("event_handler", "action")


def _is_permission_required_decorator(
    deco: ast.expr, bindings: Optional[dict[str, Any]] = None
) -> bool:
    """True if ``deco`` is djust's ``@permission_required(...)`` per-handler gate.

    Resolved by what the decorator binds to, not its local name (#3093): an
    aliased import (``permission_required as require_permission``) or a dotted
    ``decorators.permission_required`` is the gate -- and aliasing is forced
    whenever the view also sets the ``permission_required`` class attribute,
    which shadows the decorator in the class body. Django's
    ``django.contrib.auth.decorators.permission_required`` is not the gate.
    Only a target that is positively not the gate is rejected; anything
    undecidable (a project's own wrapper, a module that is not loaded, an
    ambiguous or relative binding) keeps the name match. Never imports the
    scanned code (see ``djust.checks._ast_bindings``).
    """
    from djust.checks._ast_bindings import is_djust_permission_gate

    return is_djust_permission_gate(deco, bindings or {})


def _class_attr_is_truthy(node: "ast.ClassDef", attr_name: str) -> bool:
    """True if the class body assigns ``attr_name = <truthy-literal>``.

    Conservative: only counts an assignment whose value is a constant we can
    statically evaluate as truthy (``True``, a non-empty string, a non-zero
    number) OR a non-empty list/tuple/set of perms. A bare-name / call value is
    treated as truthy too (e.g. ``permission_required = SOME_PERMS``) since the
    author clearly intends to gate.
    """
    for item in node.body:
        if isinstance(item, ast.Assign):
            targets = item.targets
        elif isinstance(item, ast.AnnAssign):
            targets = [item.target] if item.target is not None else []
        else:
            continue
        for tgt in targets:
            if isinstance(tgt, ast.Name) and tgt.id == attr_name:
                value = item.value
                if value is None:
                    return False
                if isinstance(value, ast.Constant):
                    return bool(value.value)
                if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                    return len(value.elts) > 0
                # Name / Call / Attribute reference -> assume an intentional gate.
                return True
    return False


def _class_declares_view_auth(node: "ast.ClassDef") -> bool:
    """True if this LiveView clearly declares view-level (mount) authorization.

    Signals (any one suffices):
      * a truthy ``login_required`` / ``permission_required`` class attribute;
      * an overridden ``check_permissions`` method;
      * a Django/djust auth mixin (AccessMixin family) in the bases;
      * an auth-performing ``dispatch`` override or
        ``@method_decorator(login_required, name="dispatch")`` on the class.
    """
    if _class_attr_is_truthy(node, "login_required") or _class_attr_is_truthy(
        node, "permission_required"
    ):
        return True
    for item in node.body:
        if (
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == "check_permissions"
        ):
            return True
    for base in node.bases:
        base_name = None
        if isinstance(base, ast.Name):
            base_name = base.id
        elif isinstance(base, ast.Attribute):
            base_name = base.attr
        if base_name in _AUTH_MIXIN_BASE_NAMES:
            return True
    if _liveview_auth_dispatch_method(node) is not None:
        return True
    for deco in node.decorator_list:
        if _is_dispatch_auth_method_decorator(deco):
            return True
    return False


def _class_gates_events(node: "ast.ClassDef") -> bool:
    """True if the class overrides a per-event authorization hook.

    A custom ``check_handler_permission`` / ``check_event_permission`` override
    means the view authorizes individual events itself, so S009 must stay
    silent (avoid false positives on views with their own event-auth layer).
    """
    for item in node.body:
        if (
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name in _EVENT_GATE_METHOD_NAMES
        ):
            return True
    return False


def _ungated_event_handlers(
    node: "ast.ClassDef",
    bindings: Optional[dict[str, Any]] = None,
) -> Iterator[Union[ast.FunctionDef, ast.AsyncFunctionDef]]:
    """Yield public ``@event_handler`` method nodes with no per-handler auth gate.

    Yields nothing unless the class declares view-level auth (so the gap is
    real) and does not gate events itself. A handler is yielded only when it is
    public (name does not start with ``_``), is decorated with
    ``@event_handler`` / ``@action``, carries no ``@permission_required``, and
    does not look read-only (see ``_READ_ONLY_HANDLER_PREFIXES``).
    """
    if not _class_declares_view_auth(node):
        return
    if _class_gates_events(node):
        return
    for item in node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if item.name.startswith("_"):
            continue
        decos = item.decorator_list
        if not any(_is_event_handler_decorator(d) for d in decos):
            continue
        if any(_is_permission_required_decorator(d, bindings) for d in decos):
            continue
        if item.name.startswith(_READ_ONLY_HANDLER_PREFIXES):
            continue
        yield item


# ---------------------------------------------------------------------------
# S011 (#1854 / #1848) -- inline <script> in a LiveView template without CSP
# ---------------------------------------------------------------------------
#
# An inline <script> with executable content emitted inside a LiveView template
# (dj-view / dj-root region) is doubly problematic:
#   1. CSP: shipping inline executable JS means a strict Content-Security-Policy
#      (no 'unsafe-inline', no per-script nonce) would block it.
#   2. #1848: morphdom does NOT execute <script> tags it inserts/re-creates, so
#      an inline <script> inside the dj-root silently never runs after the
#      #1610 WS-mount morph -- handlers it registers never fire, no console
#      error.
# Both point the developer to the same fix: move page JS to a static module /
# a base-template block rendered AFTER the dj-root, or add a CSP nonce.
#
# S011 fires ONLY when (a) the template is a LiveView template (has dj-view or
# dj-root), (b) it contains an inline executable <script> (NOT src-include, NOT
# a data block like type="application/json" / "text/template"), AND (c) no CSP
# is configured project-wide (no django-csp middleware, no CSP/SECURE_CSP
# setting). Low false-positive by construction; suppress with
# ``{# noqa: S011 #}`` on the script line or globally via suppress_checks.

# Matches a <script ...> OPEN tag (captures the attribute text up to '>').
_SCRIPT_OPEN_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
# Extract a type="..."/'...' attribute value from a script open tag's attrs.
# Anchor with ``(?<![\w-])`` not a bare ``\b`` so ``data-type`` / a custom
# ``x-type`` attribute is not mistaken for the real ``type`` attribute (#1517).
_SCRIPT_TYPE_RE = re.compile(r"""(?<![\w-])type\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
# Detect a src= attribute (external script — has no inline body to block/skip).
# ``(?<![\w-])`` so ``data-src`` does not count as a real external src.
_SCRIPT_SRC_RE = re.compile(r"""(?<![\w-])src\s*=\s*["']""", re.IGNORECASE)
# Detect a nonce= attribute (author has opted into a CSP nonce — exempt).
# ``(?<![\w-])`` so ``data-nonce`` is not mistaken for a real CSP nonce.
_SCRIPT_NONCE_RE = re.compile(r"(?<![\w-])nonce\s*=", re.IGNORECASE)
# A real HTML OPEN tag (``<div ...>``) that bears a dj-root / dj-view attribute.
# Group 1 is the element name so we can balance the subtree. Restricted to
# real tags (``<name``) so escaped doc examples (``&lt;div dj-root&gt;``) and
# attribute references never match.
_DJ_ROOT_OPEN_TAG_RE = re.compile(
    # Attribute-name boundaries as in ``mixins/template.py:_DJ_ROOT_RE`` (#2892):
    # ``\b`` also matched ``<body dj-view-transitions>``, which made the whole
    # body an S011 "root" range.
    r"<([a-zA-Z][\w-]*)\b[^>]*(?<=\s)dj-(?:root|view)(?=[\s=>/])[^>]*>",
    re.IGNORECASE,
)
# ``<pre>``/``<code>`` regions hold escaped example markup, not live DOM — any
# script inside them is documentation, never executed. Blanked before scanning
# (newlines preserved so line numbers stay accurate), mirroring
# ``_strip_verbatim_blocks`` for verbatim regions.
_PRE_CODE_BLOCK_RE = re.compile(r"<(pre|code)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)

# script "type" values that hold DATA, not executable JS (CSP-irrelevant,
# #1848-irrelevant). Anything NOT in this set (or absent / a JS type) is
# treated as executable.
_NON_EXECUTABLE_SCRIPT_TYPES = frozenset(
    {
        "application/json",
        "application/ld+json",
        "text/template",
        "text/html",
        "text/x-template",
        "text/x-handlebars-template",
        "text/markdown",
        "importmap",
        "speculationrules",
    }
)


def _script_open_is_executable_inline(attrs: str) -> bool:
    """True if a ``<script ...>`` open tag is inline executable JS.

    Excludes external scripts (``src=``), nonce-bearing scripts (author opted
    into CSP), and data blocks (``type="application/json"`` etc.). A bare
    ``<script>`` (no type) or a JS type (``text/javascript`` / ``module``) is
    executable.
    """
    if _SCRIPT_SRC_RE.search(attrs):
        return False
    if _SCRIPT_NONCE_RE.search(attrs):
        return False
    type_match = _SCRIPT_TYPE_RE.search(attrs)
    if type_match is not None:
        type_val = type_match.group(1).strip().lower()
        if type_val in _NON_EXECUTABLE_SCRIPT_TYPES:
            return False
    return True


def _blank_pre_code(content: str) -> str:
    """Replace ``<pre>``/``<code>`` block bodies with spaces (newlines kept).

    Escaped example markup inside docs lives in these blocks; scripts there are
    never executed. Keeping newlines preserves line numbers for the outer scan.
    Returns ``content`` unchanged when no such block exists (common case).
    """
    if "<pre" not in content.lower() and "<code" not in content.lower():
        return content

    def _redact(match: "re.Match") -> str:
        body = match.group(0)
        return "".join("\n" if ch == "\n" else " " for ch in body)

    return _PRE_CODE_BLOCK_RE.sub(_redact, content)


def _dj_root_ranges(content: str) -> list[tuple[int, int]]:
    """Return ``[(start, end), ...]`` char ranges of each dj-root/dj-view subtree.

    For each real opening tag bearing ``dj-root`` / ``dj-view`` we balance the
    SAME element name forward to find its matching close, so a script is only
    "inside the dj-root" if it falls within one of these ranges. This is what
    makes S011 precise: page scripts AFTER ``</div> <!-- close dj-root -->`` or
    inside a post-root ``{% block extra_scripts %}`` fall outside every range
    and are not flagged. Void/self-closing roots and unbalanced markup degrade
    safely (the range simply extends to end-of-document or is skipped).
    """
    ranges = []
    for open_match in _DJ_ROOT_OPEN_TAG_RE.finditer(content):
        tag_name = open_match.group(1).lower()
        start = open_match.start()
        # Self-closing (``<x ... />``) — empty subtree, nothing to contain.
        if open_match.group(0).rstrip().endswith("/>"):
            continue
        # Balance <tag>/</tag> from just after this opening tag.
        depth = 1
        pos = open_match.end()
        same_tag_re = re.compile(r"<(/?)" + re.escape(tag_name) + r"\b[^>]*?(/?)>", re.IGNORECASE)
        end = len(content)
        for m in same_tag_re.finditer(content, pos):
            is_close = m.group(1) == "/"
            is_self_close = m.group(2) == "/"
            if is_close:
                depth -= 1
                if depth == 0:
                    end = m.end()
                    break
            elif not is_self_close:
                depth += 1
        ranges.append((start, end))
    return ranges


def _csp_is_configured() -> bool:
    """True if the project configures a Content-Security-Policy.

    Detects (any one): django-csp middleware in ``MIDDLEWARE``; a django-csp
    ``CONTENT_SECURITY_POLICY`` setting (>=4.0); any legacy ``CSP_*`` directive
    setting; or a ``SECURE_CSP*`` setting. Conservative: any CSP signal
    silences S011 (the author has a CSP story; let them own it).
    """
    try:
        from django.conf import settings
    except Exception:  # pragma: no cover - settings always importable in practice
        return False

    middleware = getattr(settings, "MIDDLEWARE", None) or []
    for mw in middleware:
        if "csp" in str(mw).lower():
            return True

    if getattr(settings, "CONTENT_SECURITY_POLICY", None):
        return True

    for name in dir(settings):
        if name.startswith("CSP_") or name.startswith("SECURE_CSP"):
            try:
                if getattr(settings, name, None):
                    return True
            except Exception:  # pragma: no cover - defensive
                continue
    return False


@register("djust")
def check_inline_script_csp(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """S011 (#1854 / #1848): inline executable <script> in a LiveView template
    shipped without a CSP setting.

    Separate registered check (mirrors ``check_upload_client_name_path_sink``)
    so the template-scan stays out of the AST-only ``check_security`` walk.
    """
    errors: list[CheckMessage] = []
    if _is_check_suppressed("djust.S011"):
        return errors
    if _csp_is_configured():
        # The project has a CSP; inline-script handling is the author's call.
        return errors

    tpl_dirs = _get_template_dirs()
    if not tpl_dirs:
        return errors

    for filepath in _iter_template_files(tpl_dirs):
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue

        # Blank <pre>/<code> example markup so escaped/doc scripts never match.
        scan = _blank_pre_code(_blank_template_comments(content))

        # Only flag scripts that fall INSIDE a real dj-root/dj-view subtree —
        # that is the #1610/#1848 morph region. A page script after the dj-root
        # closes (or in a post-root {% block extra_scripts %}) is outside every
        # range and correctly ignored. This is what keeps S011 precise.
        ranges = _dj_root_ranges(scan)
        if not ranges:
            continue

        relpath = os.path.relpath(filepath)
        source_lines = [""] + content.splitlines()
        _line_counter = LineCounter(content)
        for match in _SCRIPT_OPEN_RE.finditer(scan):
            if not _script_open_is_executable_inline(match.group(1)):
                continue
            pos = match.start()
            if not any(lo <= pos < hi for lo, hi in ranges):
                continue
            lineno = _line_counter.line_at(pos)
            if _has_noqa(source_lines, lineno, "S011"):
                continue
            errors.append(
                DjustWarning(
                    "%s:%d -- inline <script> with executable JS inside a "
                    "LiveView template and no Content-Security-Policy is "
                    "configured. Inline scripts inside the dj-root are not "
                    "re-executed after djust morphs the mount HTML (#1848), "
                    "and a strict CSP would block them." % (relpath, lineno),
                    hint=(
                        "Move page JS into a static module (served from "
                        "static/, registered on DOMContentLoaded + a "
                        "MutationObserver for morph-managed regions), or into a "
                        "base-template block rendered AFTER the dj-root "
                        "</div>. If the inline script is intentional, add a CSP "
                        'nonce (nonce="{{ request.csp_nonce }}" with '
                        "django-csp) or place it outside the dj-root. Suppress "
                        "with `{# noqa: S011 #}` on the script line or via "
                        "DJUST_CONFIG {'suppress_checks': ['S011']}."
                    ),
                    id="djust.S011",
                    fix_hint=(
                        "Move the inline <script> at line %d in `%s` to a "
                        "static JS module or a post-dj-root base block, or add "
                        "a CSP nonce." % (lineno, relpath)
                    ),
                    file_path=filepath,
                    line_number=lineno,
                )
            )

    return errors


# ---------------------------------------------------------------------------
# S013 -- ADR-035 edit adapter with neither scoping nor object permission
# ---------------------------------------------------------------------------


def _model_form_hook_owner(cls: type, name: str) -> Optional[type]:
    """The class that defines ``name`` for ``cls``, or None for djust's own."""
    from djust.forms import ModelFormMixin
    from djust.live_view import LiveView

    framework = {*ModelFormMixin.__mro__, *LiveView.__mro__}
    for owner in cls.__mro__:
        if name in vars(owner):
            return None if owner in framework else owner
    return None


@register("djust")
def check_model_form_object_policy(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """``djust.S013``: a ``ModelFormMixin`` view that edits any row by id.

    With neither ``get_queryset()`` nor ``has_object_permission()`` overridden,
    every signed-in user who passes the view-level checks can edit every row of
    ``model`` by changing the id in the URL (ADR-035, owner decision Q5). The
    default stays permissive, as Django's ``UpdateView`` is; this says so.
    Nothing is constructed, mounted or queried.
    """
    if _is_check_suppressed("S013"):
        return []
    try:
        from djust.forms import ModelFormMixin
        from djust.live_view import LiveView
    except ImportError:
        return []
    from djust.checks.components import _routed_liveview_classes
    from djust.checks.utils import _is_framework_internal_class, _walk_subclasses

    # Walk the URLconf first: importing it is what registers routed views (#2559).
    routed = set(_routed_liveview_classes())
    candidates = {cls for cls in routed if issubclass(cls, ModelFormMixin)}
    candidates.update(_walk_subclasses(ModelFormMixin))
    messages: list[CheckMessage] = []
    for cls in sorted(candidates, key=lambda c: (c.__module__, c.__qualname__)):
        if (
            not issubclass(cls, LiveView)
            or _is_framework_internal_class(cls)
            or cls.__dict__.get("abstract") is True
        ):
            continue
        if _model_form_hook_owner(cls, "get_queryset") or _model_form_hook_owner(
            cls, "has_object_permission"
        ):
            continue
        try:
            file_path = inspect.getsourcefile(cls) or ""
            source_lines, line_number = inspect.getsourcelines(cls)
        except (OSError, TypeError):
            file_path, source_lines, line_number = "", [], 0
        # ``_has_noqa`` reads 1-based line numbers; the class line comes first.
        if source_lines and _has_noqa(["", *source_lines], 1, "S013"):
            continue
        label = "%s.%s" % (cls.__module__, cls.__qualname__)
        messages.append(
            DjustWarning(
                "%s lets any user who can open the view edit any %s by its id."
                % (label, getattr(getattr(cls, "model", None), "__name__", "object")),
                hint=(
                    "Override get_queryset() to limit the rows this user may edit, "
                    "or has_object_permission() to authorize each object."
                ),
                id="djust.S013",
                fix_hint=(
                    "Scope `%s.get_queryset()` to the requesting user, or add "
                    "`has_object_permission(self, request, obj)`." % label
                ),
                file_path=file_path,
                line_number=line_number or None,
            )
        )
    return messages


@register("djust")
def check_editable_secret_floor_fields(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """``djust.S014``: a ``ModelForm`` with an editable SECRET-LIKE floor field (#3797).

    djust draws such a field (``password``, ``api_token``, ``secret_key``, ... : a floor field the
    model floor already holds, :func:`djust.serialization._floor_field_is_secret`) WITHOUT its stored
    value, and a browser posts an empty control as ``""``: an untouched re-save of the form overwrites
    the column. Nothing at render time can prevent that on a plain ``ModelForm`` in a classic view;
    only ``disabled=True`` on the form field does (Django then ignores what is posted and keeps the
    initial value). ``FormMixin.get_form()`` sets it for a form that edits an existing row, so a
    djust edit view is protected; this reports the forms that are not. Static: the form CLASS's
    fields (``base_fields``), so a field added in ``__init__`` is not seen. Nothing is constructed,
    mounted or queried.
    """
    if _is_check_suppressed("S014"):
        return []
    try:
        from django import forms as django_forms

        from djust.serialization import (
            _floor_field_is_secret,
            _floor_field_readable,
            _floor_for_model,
            _form_password_names,
            _widget_keeps_its_value,
            field_has_password_widget,
        )
    except ImportError:
        return []
    from djust.checks.utils import _is_framework_internal_class, _walk_subclasses

    messages: list[CheckMessage] = []
    seen: set[type] = set()
    for cls in sorted(
        _walk_subclasses(django_forms.ModelForm), key=lambda c: (c.__module__, c.__qualname__)
    ):
        module = getattr(cls, "__module__", "") or ""
        if (
            cls in seen
            or module.split(".", 1)[0] == "django"
            or module.rsplit(".", 1)[-1].startswith("test")
            or _is_framework_internal_class(cls)
        ):
            continue
        seen.add(cls)
        model = getattr(getattr(cls, "_meta", None), "model", None)
        base_fields = getattr(cls, "base_fields", None)
        if model is None or not base_fields:
            continue
        try:
            floor = _floor_for_model(model, _form_password_names(base_fields))
            exposed = [
                name
                for name, field in base_fields.items()
                if not _floor_field_readable(floor, name)
                and _floor_field_is_secret(floor, name, field)
                and not field_has_password_widget(field)
                and not _widget_keeps_its_value(field.widget)
                and not getattr(field, "disabled", False)
            ]
        except Exception:  # noqa: BLE001 - a model the floor cannot be read for is not reported
            continue
        if not exposed:
            continue
        try:
            file_path = inspect.getsourcefile(cls) or ""
            source_lines, line_number = inspect.getsourcelines(cls)
        except (OSError, TypeError):
            file_path, source_lines, line_number = "", [], 0
        if source_lines and _has_noqa(["", *source_lines], 1, "S014"):
            continue
        label = "%s.%s" % (module, cls.__qualname__)
        names = ", ".join(sorted(exposed))
        messages.append(
            DjustWarning(
                "%s has editable secret field(s) on the serialization floor (%s): djust draws them "
                "without their stored value, so submitting the form unchanged saves them as empty."
                % (label, names),
                hint=(
                    "Declare the form field disabled=True (Django then ignores the posted value and "
                    "keeps the stored one), leave it out of Meta.fields, or opt the model field out "
                    "of the floor with djust_serialize_sensitive_fields. A FormMixin view that edits "
                    "an existing row sets disabled=True itself."
                ),
                id="djust.S014",
                fix_hint=(
                    "In `%s.__init__` (or on the field): `self.fields[%r].disabled = True`."
                    % (label, sorted(exposed)[0])
                ),
                file_path=file_path,
                line_number=line_number or None,
            )
        )
    return messages


#: How many ``self.<helper>()`` hops the S015 source scan follows from a member.
_S015_HOP_DEPTH = 3


def _member_function(model: type, name: str) -> Any:
    """The function behind *name* on *model* (a method's function, a property's getter), or None."""
    for klass in model.__mro__:
        if name in vars(klass):
            attr = vars(klass)[name]
            if isinstance(attr, property):
                return attr.fget
            if isinstance(attr, (staticmethod, classmethod)):
                return attr.__func__
            return attr if inspect.isfunction(attr) else None
    return None


def _self_reads(func: Any) -> Optional[tuple[set[str], set[str]]]:
    """``(names read off self, names called off self)`` in *func*'s source, or None when the source
    cannot be read or parsed (a method built with ``exec``, a C function): such a member is skipped.
    ``getattr(self, "<name>")`` with a literal name counts as a read."""
    import textwrap

    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError, IndentationError):
        return None
    reads: set[str] = set()
    calls: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        ):
            reads.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "self"
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            reads.add(node.args[1].value)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ):
            calls.add(node.func.attr)
    return reads, calls


def _excluded_fields_read_by(model: type, name: str, excluded: frozenset[str]) -> set[str]:
    """The excluded fields member *name* of *model* reads, directly or through up to
    ``_S015_HOP_DEPTH`` hops of ``self.<other member>`` (a helper method or a property)."""
    found: set[str] = set()
    visited: set[str] = set()
    frontier = [(name, 0)]
    while frontier:
        member, depth = frontier.pop()
        if member in visited:
            continue
        visited.add(member)
        func = _member_function(model, member)
        if func is None:
            continue
        scanned = _self_reads(func)
        if scanned is None:
            continue
        reads, calls = scanned
        found |= reads & excluded
        if depth < _S015_HOP_DEPTH:
            for other in (reads | calls) - excluded:
                frontier.append((other, depth + 1))
    return found


def _zero_arg_template_callable(func: Any) -> bool:
    """Can a template call *func* (``{{ obj.name }}``)? No required argument besides ``self``, and
    not marked ``alters_data`` (Django's template engine refuses those)."""
    if getattr(func, "alters_data", False):
        return False
    try:
        params = list(inspect.signature(func).parameters.values())[1:]
    except (TypeError, ValueError):
        return False
    return all(
        p.default is not inspect.Parameter.empty
        or p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for p in params
    )


def _serialized_members(model: type) -> list[str]:
    """The computed members a template can read off *model*: explicit ``get_*`` methods and
    ``@property`` values defined on a class above ``models.Model`` in the MRO (inherited ones such as
    ``AbstractUser.get_full_name`` included), the set ``_add_safe_model_methods`` and
    ``_add_property_values`` collect; and every other public zero-argument method of the
    application's own classes, which the floor proxy answers as a call (``{{ u.label }}``,
    ``_FlooredCall``; train/2.0-ah review S6). A plain method inherited from a ``django.*`` class
    (``clean``, ``natural_key``) is not one an application wrote, and is left out."""
    from django.db import models as dj_models

    names: set[str] = set()
    for klass in model.__mro__:
        if klass is dj_models.Model:
            break
        own = not (getattr(klass, "__module__", "") or "").startswith("django.")
        for attr_name, attr in vars(klass).items():
            if isinstance(attr, property):
                names.add(attr_name)
            elif attr_name.startswith("get_") and inspect.isfunction(attr):
                names.add(attr_name)
            elif (
                own
                and not attr_name.startswith("_")
                and inspect.isfunction(attr)
                and _zero_arg_template_callable(attr)
            ):
                names.add(attr_name)
    return sorted(names)


@register("djust")
def check_excluded_field_derived_reads(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """``djust.S015``: a model's ``get_*()`` / ``@property`` reads a field its ``djust_exclude_fields``
    hides (#3955).

    ``djust_exclude_fields`` keeps the FIELD out of the serialized row and off the floor proxy, but the
    eager serializer still collects explicit ``get_*`` methods and ``@property`` values, and the floor
    proxy still answers a zero-argument method: ``get_full_name()`` renders the ``last_name`` a custom
    ``User`` excluded. Static: the members' source is parsed (``self.<field>``, ``getattr(self,
    "<field>")``, and up to three hops of ``self.<helper>``); nothing is called. A member whose source
    cannot be read is skipped. Warning only.
    """
    if _is_check_suppressed("S015"):
        return []
    try:
        from django.apps import apps
    except ImportError:  # pragma: no cover - Django is a dependency
        return []

    messages: list[CheckMessage] = []
    for model in sorted(apps.get_models(), key=lambda m: (m.__module__, m.__qualname__)):
        module = getattr(model, "__module__", "") or ""
        if module.split(".", 1)[0] == "django":
            continue
        raw = getattr(model, "djust_exclude_fields", None)
        if not raw or isinstance(raw, str):
            continue
        try:
            excluded = frozenset(str(name) for name in raw)
        except TypeError:
            continue
        for member in _serialized_members(model):
            if member in excluded:
                continue
            leaked = _excluded_fields_read_by(model, member, excluded)
            if not leaked:
                continue
            label = "%s.%s" % (module, model.__qualname__)
            names = ", ".join(sorted(leaked))
            messages.append(
                DjustWarning(
                    "%s.%s reads %s, which %s.djust_exclude_fields hides: djust still serializes the "
                    "computed value, so the excluded data reaches the template."
                    % (label, member, names, model.__qualname__),
                    hint=(
                        "Add %r to djust_exclude_fields too, or list the fields a template may read "
                        "in djust_serializable_fields." % member
                    ),
                    id="djust.S015",
                    fix_hint=(
                        "On `%s`: `djust_exclude_fields = [..., %r]`."
                        % (model.__qualname__, member)
                    ),
                )
            )
    return messages
