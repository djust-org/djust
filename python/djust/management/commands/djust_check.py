"""
Management command for running djust framework checks with pretty output.

Usage:
    python manage.py djust_check                  # all checks
    python manage.py djust_check --category security
    python manage.py djust_check --json           # CI-friendly JSON output
    python manage.py djust_check --format json    # enhanced JSON with fix_hints and binding coverage
    python manage.py djust_check --fix            # auto-fix safe issues
"""

import ast
import json
from typing import Optional, Any
import logging
import os
import re

from django.core.checks import Error, Warning, run_checks
from django.core.management.base import CommandParser, BaseCommand

logger = logging.getLogger(__name__)

# Map check IDs to categories
_CATEGORY_PREFIXES = {
    "config": ("C0", "C00"),
    "liveview": ("V0", "V00"),
    "security": ("S0", "S00"),
    "templates": ("T0", "T00"),
    "quality": ("Q0", "Q00"),
}

CATEGORIES = list(_CATEGORY_PREFIXES.keys())

# Check IDs that are safe for auto-fix
_SAFE_FIX_IDS = frozenset({"djust.V004", "djust.T001", "djust.T004"})


def _check_id_suffix(check_id: Optional[str]) -> str:
    """Extract the suffix after 'djust.' from a check ID."""
    if check_id and check_id.startswith("djust."):
        return check_id[len("djust.") :]
    return check_id or ""


def _category_for_check(check_id: Optional[str]) -> str:
    """Return the category name for a check ID, or 'other'."""
    suffix = _check_id_suffix(check_id)
    for category, prefixes in _CATEGORY_PREFIXES.items():
        if any(suffix.startswith(p) for p in prefixes):
            return category
    return "other"


def _severity_label(check: Any) -> tuple[str, str]:
    """Return (label, style_method_name) for a check."""
    if isinstance(check, Error) or check.level >= 40:
        return "ERROR", "ERROR"
    if isinstance(check, Warning) or check.level >= 30:
        return "WARNING", "WARNING"
    return "INFO", "HTTP_INFO"


def _has_fix_hint(check: Any) -> bool:
    """Return True if check has a non-empty fix_hint attribute."""
    return bool(getattr(check, "fix_hint", ""))


def _is_fixable(check: Any) -> bool:
    """Return True if the check can be safely auto-fixed."""
    return check.id in _SAFE_FIX_IDS and _has_fix_hint(check)


# ---------------------------------------------------------------------------
# Auto-fix implementations
# ---------------------------------------------------------------------------


def _line_count(path: str) -> int:
    """Number of lines in *path*, or 0 when it cannot be read."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except (OSError, UnicodeDecodeError):
        return 0


def _with_event_handler_import(lines: list[str], line_number: int) -> Optional[list[str]]:
    """*lines* with ``event_handler`` imported above the statement at *line_number*.

    Returns the lines unchanged when a module-level import above it already binds
    the name, and None when the source does not parse. The position comes from the
    syntax tree: the last line that starts with ``from`` or ``import`` can be the
    first line of a parenthesised import, or be inside a function.
    """
    try:
        tree = ast.parse("".join(lines))
    except (SyntaxError, ValueError):
        return None

    insert_at = 0
    for position, node in enumerate(tree.body):
        end = node.end_lineno or node.lineno
        if end >= line_number:
            break  # the class that holds the method
        is_docstring = (
            position == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if is_docstring or isinstance(node, (ast.Import, ast.ImportFrom)):
            insert_at = end
        if isinstance(node, ast.ImportFrom) and node.module in ("djust", "djust.decorators"):
            if any(alias.name == "event_handler" and not alias.asname for alias in node.names):
                return lines
    if insert_at and not lines[insert_at - 1].endswith("\n"):
        return None
    return [
        *lines[:insert_at],
        "from djust.decorators import event_handler\n",
        *lines[insert_at:],
    ]


def _fix_v004_add_event_handler(check: Any) -> Optional[str]:
    """Add @event_handler() decorator to a method missing it.

    Returns a description of what was fixed, or None if fix failed.
    """
    file_path = getattr(check, "file_path", "")
    line_number = getattr(check, "line_number", None)
    if not file_path or not line_number or not os.path.isfile(file_path):
        return None

    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return None

    # line_number is 1-indexed
    idx = line_number - 1
    if idx < 0 or idx >= len(lines):
        return None

    target_line = lines[idx]
    # Verify it looks like a def line
    stripped = target_line.lstrip()
    if not stripped.startswith(("def ", "async def ")):
        return None
    original_count = len(lines)

    # Calculate indentation
    indent = target_line[: len(target_line) - len(stripped)]

    # Check if @event_handler is already on the line above
    if idx > 0 and "event_handler" in lines[idx - 1]:
        return None

    imported = _with_event_handler_import(lines, line_number)
    if imported is None:
        return None
    lines = list(imported)
    # The import may have moved the def down.
    idx += len(lines) - original_count
    lines.insert(idx, indent + "@event_handler()\n")

    try:
        ast.parse("".join(lines))
    except (SyntaxError, ValueError):
        return None

    try:
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    except OSError:
        return None

    return "Added @event_handler() decorator at %s:%d" % (
        os.path.relpath(file_path),
        line_number,
    )


def _fix_t001_replace_deprecated_attr(check: Any) -> Optional[str]:
    """Replace deprecated @click with dj-click in templates.

    Returns a description of what was fixed, or None if fix failed.
    """
    file_path = getattr(check, "file_path", "")
    if not file_path or not os.path.isfile(file_path):
        return None

    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return None

    # Extract old_attr from the message (e.g., "@click")
    msg = str(check.msg)
    match = re.search(r"deprecated '(@\w+)'", msg)
    if not match:
        return None

    old_attr = match.group(1)
    new_attr = old_attr.replace("@", "dj-")

    new_content = content.replace(old_attr + "=", new_attr + "=")
    if new_content == content:
        return None

    try:
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write(new_content)
    except OSError:
        return None

    return "Replaced '%s=' with '%s=' in %s" % (
        old_attr,
        new_attr,
        os.path.relpath(file_path),
    )


def _fix_t004_document_to_window(check: Any) -> Optional[str]:
    """Replace document.addEventListener with window.addEventListener for djust events.

    Returns a description of what was fixed, or None if fix failed.
    """
    file_path = getattr(check, "file_path", "")
    line_number = getattr(check, "line_number", None)
    if not file_path or not line_number or not os.path.isfile(file_path):
        return None

    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return None

    idx = line_number - 1
    if idx < 0 or idx >= len(lines):
        return None

    line = lines[idx]
    if "document" not in line or "addEventListener" not in line:
        return None

    # Only replace document.addEventListener for djust: events on this line
    new_line = re.sub(
        r"document\s*\.\s*addEventListener\s*\(\s*(['\"])djust:",
        r"window.addEventListener(\1djust:",
        line,
    )
    if new_line == line:
        return None

    lines[idx] = new_line

    try:
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    except OSError:
        return None

    return "Replaced document.addEventListener with window.addEventListener at %s:%d" % (
        os.path.relpath(file_path),
        line_number,
    )


def _binding_coverage(category: Optional[str]) -> Optional[dict[str, Any]]:
    """ADR-037's binding coverage, when template checks are in scope."""
    if category not in (None, "templates"):
        return None
    try:
        from djust.checks.bindings import binding_reports, coverage
    except ImportError:
        return None
    return coverage(binding_reports())


_FIX_HANDLERS = {
    "djust.V004": _fix_v004_add_event_handler,
    "djust.T001": _fix_t001_replace_deprecated_attr,
    "djust.T004": _fix_t004_document_to_window,
}


class Command(BaseCommand):
    help = "Run djust framework checks with pretty output"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--category",
            choices=CATEGORIES,
            help="Only run checks for a specific category: %s" % ", ".join(CATEGORIES),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="json_output",
            help="Output results as JSON (CI-friendly)",
        )
        parser.add_argument(
            "--format",
            choices=["text", "json"],
            default="text",
            dest="output_format",
            help="Output format: 'text' (default) or 'json' (enhanced with fix_hints)",
        )
        parser.add_argument(
            "--fix",
            action="store_true",
            dest="auto_fix",
            help="Automatically apply safe fixes",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        category = options.get("category")
        json_output = options.get("json_output", False)
        output_format = options.get("output_format", "text")
        auto_fix = options.get("auto_fix", False)

        # Ensure checks module is imported so @register decorators fire
        try:
            import djust.checks  # noqa: F401
        except ImportError:
            pass  # checks module not installed — skip @register decorators

        # Run all checks tagged with "djust"
        all_checks = run_checks(tags=["djust"])

        # Filter by category if requested
        if category:
            all_checks = [c for c in all_checks if _category_for_check(c.id) == category]

        # Auto-fix mode
        if auto_fix:
            self._apply_fixes(all_checks)
            return

        # Output format selection
        if json_output:
            # Legacy --json flag: original format without fix_hints
            self._output_json(all_checks)
        elif output_format == "json":
            # New --format json: enhanced format with fix_hints
            self._output_json_enhanced(all_checks, _binding_coverage(category))
        else:
            self._output_pretty(all_checks, category)
            data = _binding_coverage(category)
            if data is not None:
                from djust.checks.bindings import summary_line

                self.stdout.write(summary_line(data))

    def _output_json(self, checks: list[Any]) -> None:
        """Output checks as JSON for CI pipelines (legacy format)."""
        results = []
        for check in checks:
            label, _ = _severity_label(check)
            results.append(
                {
                    "id": check.id,
                    "severity": label.lower(),
                    "category": _category_for_check(check.id),
                    "message": str(check.msg),
                    "hint": check.hint or "",
                }
            )

        summary = {
            "total": len(results),
            "errors": sum(1 for r in results if r["severity"] == "error"),
            "warnings": sum(1 for r in results if r["severity"] == "warning"),
            "info": sum(1 for r in results if r["severity"] == "info"),
        }

        output = {"checks": results, "summary": summary}
        self.stdout.write(json.dumps(output, indent=2))

    def _output_json_enhanced(
        self, checks: list[Any], binding_coverage: Optional[dict[str, Any]] = None
    ) -> None:
        """Output checks as enhanced JSON with fix_hints, file paths, and line numbers.

        Binding findings (ADR-037) also carry ``owner``, ``binding``, ``expected``
        and ``supplied`` when known, and the output gains a ``coverage`` object.
        """
        results = []
        fixable_count = 0
        for check in checks:
            label, _ = _severity_label(check)
            fix_hint = getattr(check, "fix_hint", "") or ""
            file_path = getattr(check, "file_path", "") or ""
            line_number = getattr(check, "line_number", None)
            is_fixable = _is_fixable(check)
            if is_fixable:
                fixable_count += 1

            entry = {
                "id": check.id,
                "severity": label.lower(),
                "category": _category_for_check(check.id),
                "message": str(check.msg),
                "hint": check.hint or "",
                "fix_hint": fix_hint,
                "fixable": is_fixable,
            }
            if file_path:
                entry["file_path"] = file_path
            if line_number is not None:
                entry["line_number"] = line_number
            for name in ("owner", "binding", "expected", "supplied"):
                value = getattr(check, name, None)
                if value is not None and value != "":
                    entry[name] = value

            results.append(entry)

        summary = {
            "total": len(results),
            "errors": sum(1 for r in results if r["severity"] == "error"),
            "warnings": sum(1 for r in results if r["severity"] == "warning"),
            "info": sum(1 for r in results if r["severity"] == "info"),
            "fixable": fixable_count,
        }

        output: dict[str, Any] = {"checks": results, "summary": summary}
        if binding_coverage is not None:
            output["coverage"] = binding_coverage
        self.stdout.write(json.dumps(output, indent=2))

    def _output_pretty(self, checks: list[Any], category: Optional[str]) -> None:
        """Output checks with colour-coded severity."""
        if not checks:
            scope = " (%s)" % category if category else ""
            self.stdout.write(self.style.SUCCESS("All djust checks passed%s!" % scope))
            return

        # Group by category
        by_category: dict[str, list[Any]] = {}
        for check in checks:
            cat = _category_for_check(check.id)
            by_category.setdefault(cat, []).append(check)

        # Print header
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("djust check results"))
        self.stdout.write(self.style.MIGRATE_HEADING("=" * 60))

        error_count = 0
        warning_count = 0
        info_count = 0

        for cat in CATEGORIES + ["other"]:
            cat_checks = by_category.get(cat)
            if not cat_checks:
                continue

            self.stdout.write("")
            self.stdout.write(self.style.MIGRATE_LABEL("  [%s]" % cat.upper()))

            for check in cat_checks:
                label, style_name = _severity_label(check)

                if label == "ERROR":
                    error_count += 1
                    styled = self.style.ERROR("  %s %s: %s" % (label, check.id, check.msg))
                elif label == "WARNING":
                    warning_count += 1
                    styled = self.style.WARNING("  %s %s: %s" % (label, check.id, check.msg))
                else:
                    info_count += 1
                    styled = self.style.HTTP_INFO("  %s %s: %s" % (label, check.id, check.msg))

                self.stdout.write(styled)
                if check.hint:
                    self.stdout.write("    HINT: %s" % check.hint)

        # Summary
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("-" * 60))
        parts = []
        if error_count:
            parts.append(self.style.ERROR("%d error(s)" % error_count))
        if warning_count:
            parts.append(self.style.WARNING("%d warning(s)" % warning_count))
        if info_count:
            parts.append(self.style.HTTP_INFO("%d info" % info_count))
        self.stdout.write("  Summary: %s" % ", ".join(parts))
        self.stdout.write("")

    def _apply_fixes(self, checks: list[Any]) -> None:
        """Apply safe auto-fixes and report results."""
        fixable = [c for c in checks if _is_fixable(c)]
        unsafe = [c for c in checks if not _is_fixable(c) and _has_fix_hint(c)]

        if not fixable and not unsafe:
            self.stdout.write(self.style.SUCCESS("No fixable issues found."))
            return

        # Apply safe fixes
        fixed = []
        failed = []
        # A fix only inserts lines at or above its finding. So go down each file and
        # move the later findings by the number of lines the file has grown.
        grown: dict[str, int] = {}
        for check in sorted(fixable, key=lambda c: getattr(c, "line_number", None) or 0):
            handler = _FIX_HANDLERS.get(check.id)
            if handler:
                path = getattr(check, "file_path", "") or ""
                before = _line_count(path)
                if getattr(check, "line_number", None):
                    check.line_number += grown.get(path, 0)
                result = handler(check)
                grown[path] = grown.get(path, 0) + _line_count(path) - before
                if result:
                    fixed.append(result)
                else:
                    failed.append(check)
            else:
                failed.append(check)

        # Report fixed issues
        if fixed:
            self.stdout.write("")
            self.stdout.write(self.style.SUCCESS("Fixed %d issue(s):" % len(fixed)))
            for desc in fixed:
                self.stdout.write(self.style.SUCCESS("  + %s" % desc))

        if failed:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("Failed to fix %d issue(s):" % len(failed)))
            for check in failed:
                self.stdout.write(self.style.WARNING("  - %s: %s" % (check.id, check.msg)))

        # Report unsafe issues that need manual attention
        if unsafe:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("%d issue(s) require manual fixes:" % len(unsafe)))
            for check in unsafe:
                fix_hint = getattr(check, "fix_hint", "")
                self.stdout.write(self.style.WARNING("  - %s: %s" % (check.id, check.msg)))
                if fix_hint:
                    self.stdout.write("    FIX: %s" % fix_hint)

        # Summary
        self.stdout.write("")
        total_checks = len(checks)
        self.stdout.write(
            "  Total: %d issues, %d fixed, %d need manual attention"
            % (total_checks, len(fixed), len(unsafe) + len(failed))
        )
