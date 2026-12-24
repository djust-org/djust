"""Command-line tools, system checks and theme generators: bugs from the 2026-12 review."""

from __future__ import annotations

import ast
import importlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest
from django.core.management import call_command

from djust.checks import utils as check_utils
from tests.git_env import GIT_EXECUTION_VARS


@pytest.fixture(autouse=True)
def _no_inherited_git_env(monkeypatch):
    """Under a git hook an inherited GIT_DIR would aim this module's git commands at
    the real repository (#2608, #3179)."""
    for var in GIT_EXECUTION_VARS:
        monkeypatch.delenv(var, raising=False)


# --- source scanners ---------------------------------------------------------


def _touch(root, *paths, text="x = 1\n"):
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def test_scanners_do_not_enter_skipped_directories(tmp_path):
    _touch(
        tmp_path,
        "views.py",
        "sub/more.py",
        ".venv/lib/foo/m.py",
        "tests/deep/t.py",
        "static/app.js",
        "node_modules/react/cjs/index.js",
    )
    python = {os.path.relpath(p, tmp_path) for p in check_utils._iter_python_files([str(tmp_path)])}
    scripts = {os.path.relpath(p, tmp_path) for p in check_utils._iter_js_files([str(tmp_path)])}
    assert python == {"views.py", "sub/more.py"}
    assert scripts == {"static/app.js"}


def test_dangling_symlink_and_null_byte_are_skipped(tmp_path):
    lock = tmp_path / ".#views.py"
    lock.symlink_to("me@host.1234:1")  # what Emacs leaves beside an unsaved buffer
    assert list(check_utils._iter_python_files([str(tmp_path)])) == [str(lock)]
    assert check_utils._parse_python_file(str(lock)) == (None, [])
    (tmp_path / "nul.py").write_bytes(b"x = 1\0\n")
    assert check_utils._parse_python_file(str(tmp_path / "nul.py")) == (None, [])


def test_app_config_path_counts_as_the_app(settings):
    apps = [a for a in settings.INSTALLED_APPS if a != "djust"]
    settings.INSTALLED_APPS = [*apps, "djust.apps.DjustConfig"]
    names = check_utils._installed_app_names()
    assert names == [*apps, "djust"]

    from djust.checks.configuration import check_configuration

    assert "djust.C004" not in {m.id for m in check_configuration(None)}
    settings.INSTALLED_APPS = apps
    assert "djust.C004" in {m.id for m in check_configuration(None)}


# --- commands ----------------------------------------------------------------


def test_doctor_reports_a_missing_path_directory(settings, tmp_path):
    from djust.management.commands.djust_doctor import check_template_dirs

    missing = tmp_path / "templates"
    settings.TEMPLATES = [{**settings.TEMPLATES[0], "DIRS": [missing]}]
    assert str(missing) in check_template_dirs().message


def test_setup_css_runs_npx_as_two_arguments(monkeypatch, tmp_path):
    from djust.management.commands import djust_setup_css

    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(djust_setup_css.subprocess, "run", run)
    monkeypatch.chdir(tmp_path)
    djust_setup_css.Command()._build_tailwind_css("in.css", "out.css", watch=False, minify=False)
    assert calls[-1] == ["npx", "tailwindcss", "-i", "in.css", "-o", "out.css"]


@pytest.mark.parametrize(
    "source",
    [
        '{% url "home" as home_url %}{{ home_url }}',
        '{% translate "Save as draft" as hi %}{{ hi }}',
        '{% now "Y" as year %}{{ year }}',
        "{% get_current_language as LANG %}{{ LANG }}",
        "{% regroup x by c as groups %}{% for g in groups %}{{ g }}{% endfor %}",
        "{% with 1 as n %}{{ n }}{% endwith %}",
        "{% blocktranslate asvar title %}T{% endblocktranslate %}{{ title }}",
        '{{ _("Yes") }}',
        "{% comment %}{{ old }}{% endcomment %}",
        "{# {{ old }} #}",
        "{% verbatim %}{{ js }}{% endverbatim %}",
    ],
)
def test_typecheck_accepts_correct_templates(source):
    from djust.management.commands.djust_typecheck import _check_view_source

    assert _check_view_source(type("V", (), {}), None, source) is None


def test_typecheck_still_reports_and_honours_the_pragma():
    from djust.management.commands.djust_typecheck import _check_view_source

    view = type("V", (), {})
    report = _check_view_source(
        view, None, '{% translate "Save as draft" %}\n{{ draft }}{{ gone }}'
    )
    assert [(m["name"], m["line"]) for m in report["missing"]] == [("draft", 2), ("gone", 2)]
    assert _check_view_source(view, None, "{# djust_typecheck: noqa gone #}{{ gone }}") is None


def _fix(path, *names):
    from djust.management.commands.djust_check import Command

    lines = path.read_text().splitlines()
    checks = [
        SimpleNamespace(
            id="djust.V004",
            msg=name,
            fix_hint="add it",
            file_path=str(path),
            line_number=next(i for i, line in enumerate(lines, 1) if f"def {name}(" in line),
        )
        for name in names
    ]
    Command()._apply_fixes(checks)
    tree = ast.parse(path.read_text())
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.decorator_list
    }


@pytest.mark.parametrize(
    "source",
    [
        # The last import spans lines.
        "from djust import (\n    LiveView,\n)\n\n\nclass V(LiveView):\n",
        # The last line that starts with "from" is inside a function.
        '"""Doc."""\nimport os\n\n\ndef f():\n    from os import path\n    return path\n\n\nclass V:\n',
        # No import at all, and a comment first.
        "# comment\nclass V:\n",
        # An import below the class comes too late for the decorator.
        "class V0:\n    pass\n\n\nclass V:\n",
    ],
)
def test_v004_fix_leaves_a_module_that_runs(tmp_path, source):
    path = tmp_path / "views.py"
    path.write_text(
        source
        + "    def on_save(self):\n        pass\n\n"
        + "    async def on_load(self):\n        pass\n\n"
        + "    def delete_it(self):\n        pass\n\n\nimport sys\n"
    )
    # Out of order, as the checks may arrive.
    assert _fix(path, "delete_it", "on_save", "on_load") == {"on_save", "on_load", "delete_it"}
    text = path.read_text()
    assert text.count("import event_handler") == 1
    exec(compile(text, str(path), "exec"), {"__name__": "fixed"})


def test_v004_fix_uses_an_existing_import(tmp_path):
    path = tmp_path / "views.py"
    path.write_text(
        "from djust import LiveView, event_handler\n\n\nclass V(LiveView):\n"
        "    def on_save(self):\n        pass\n"
    )
    assert _fix(path, "on_save") == {"on_save"}
    assert path.read_text().count("import") == 1


# --- themes ------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("extend", [True, False])
@pytest.mark.parametrize("all_presets", [True, False])
def test_tailwind_config_is_valid_javascript(tmp_path, extend, all_presets):
    from djust.theming.tailwind import generate_tailwind_config

    path = tmp_path / "tailwind.config.js"
    path.write_text(generate_tailwind_config(extend_colors=extend, include_all_presets=all_presets))
    out = subprocess.run(
        ["node", "-p", "JSON.stringify(require(process.argv[1]).theme)", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    theme = json.loads(out.stdout)
    colors = (theme["extend"] if extend else theme)["colors"]
    assert colors["input-background"] == "hsl(var(--input-background))"
    assert colors["info"]["text"] == "hsl(var(--info-text))"  # used by generate-examples
    assert ("preset-default" in colors) is all_presets


@pytest.mark.parametrize(
    "value, expected",
    [
        ("221.2 83.2% 53.3%", (221, 83, 53)),
        ("hsl(221 83% 53%)", (221, 83, 53)),
        ("hsl(221, 83%, 53%)", (221, 83, 53)),
        ("#fff", (0, 0, 100)),
        ("oklch(1 0 0)", (0, 0, 100)),
        ("oklch(0 0 0)", (0, 0, 0)),
    ],
)
def test_shadcn_colour_formats(value, expected):
    from djust.theming.shadcn import _parse_color

    color, alpha = _parse_color(value)
    assert (color.h, color.s, color.lightness) == expected
    assert alpha == 1


def test_oklch_red_and_translucent_border():
    from djust.theming.shadcn import _parse_color, _parse_shadcn_vars

    red = _parse_color("oklch(0.62796 0.25768 29.234)")[0].to_rgb()
    assert red[0] >= 250 and red[1] <= 5 and red[2] <= 5
    # shadcn's dark border is white at 10% over a near-black page: dark, not white.
    tokens = _parse_shadcn_vars({"background": "oklch(0.145 0 0)", "border": "oklch(1 0 0 / 10%)"})
    assert 5 < tokens.border.lightness < 25


@pytest.mark.parametrize("value", ["var(--x)", "red", "", "1 2", "#12345"])
def test_unreadable_shadcn_colour_is_an_error(value):
    from djust.theming.shadcn import _parse_color

    with pytest.raises(ValueError, match="Cannot read colour"):
        _parse_color(value)


def test_shadcn_radius_units():
    from djust.theming.shadcn import _parse_radius

    assert _parse_radius("0.75rem") == 0.75
    assert _parse_radius("10px") == 0.625
    with pytest.raises(ValueError):
        _parse_radius("calc(1rem - 2px)")


def test_created_theme_package_registers_itself(tmp_path, monkeypatch):
    from djust.theming.registry import ThemeRegistry, _load_theme_package

    call_command("djust_theme", "create-package", "mybrand", "--dir", str(tmp_path), verbosity=0)
    root = tmp_path / "djust-theme-mybrand"
    monkeypatch.syspath_prepend(str(root))
    importlib.invalidate_caches()
    registry = ThemeRegistry()
    try:
        _load_theme_package(registry, "djust_theme_mybrand")
    finally:
        sys.modules.pop("djust_theme_mybrand", None)
    assert "mybrand" in registry._manifests
    assert 'DJUST_THEMES = ["djust_theme_mybrand"]' in (root / "README.md").read_text()
    assert "djust-theming" not in (root / "pyproject.toml").read_text()


def test_theme_defaults_name_a_registered_design_system():
    from djust.theming.accessibility import validate_accessibility
    from djust.theming.design_system_css import generate_design_system_css
    from djust.theming.inspector import ThemeInspector

    assert validate_accessibility().overall_score > 0
    assert generate_design_system_css()
    assert ThemeInspector().get_theme_info()


# --- deploy ------------------------------------------------------------------


@pytest.fixture
def git_project(tmp_path):
    src = tmp_path / "repo"
    _touch(src, "app/logs/__init__.py", "app/static/dist/app.js", "logs/.env", "node_modules/x.js")
    subprocess.run(["git", "init", "-q"], cwd=src, check=True)
    subprocess.run(["git", "add", "-A", "-f"], cwd=src, check=True)
    _touch(src, "media/private/upload.bin")  # never committed
    return src


def _names(src, tmp_path):
    from djust.deploy_cli import _create_tarball

    out = tmp_path / "out.tar.gz"
    _create_tarball(src, out)
    with tarfile.open(out) as tar:
        return set(tar.getnames())


def test_tarball_keeps_committed_packages_and_names_what_it_drops(git_project, tmp_path, capsys):
    # Credentials and node_modules stay out even when committed.
    assert _names(git_project, tmp_path) == {"app/logs/__init__.py", "app/static/dist/app.js"}
    assert "media/" in capsys.readouterr().err


def test_tarball_without_git_names_what_it_drops(tmp_path, capsys):
    src = tmp_path / "plain"
    _touch(src, "app.py", "app/logs/__init__.py")
    assert _names(src, tmp_path) == {"app.py"}
    assert "app/logs/" in capsys.readouterr().err


@pytest.mark.parametrize(
    "status, code", [("active", 0), ("failed", 1), ("cancelled", 1), (None, 1)]
)
def test_deploy_dir_exit_status(tmp_path, monkeypatch, status, code):
    from click.testing import CliRunner

    from djust import deploy_cli

    monkeypatch.setattr(deploy_cli, "_ensure_logged_in", lambda *a, **k: {"token": "t"})
    monkeypatch.setattr(deploy_cli, "_ensure_project_exists", lambda *a, **k: "app")
    monkeypatch.setattr(deploy_cli, "_run_deploy_doctor", lambda *a: None)
    monkeypatch.setattr(deploy_cli, "_api_headers", lambda creds: {})
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    reply = lambda code, data: SimpleNamespace(status_code=code, json=lambda: data)  # noqa: E731
    monkeypatch.setattr(
        deploy_cli.requests, "post", lambda *a, **k: reply(202, {"deployment_id": "d1"})
    )
    monkeypatch.setattr(
        deploy_cli.requests, "get", lambda *a, **k: reply(200, {"status": status or "building"})
    )
    _touch(tmp_path / "src", "app.py")
    result = CliRunner().invoke(
        deploy_cli.cli, ["deploy-dir", "app", "--dir", str(tmp_path / "src"), "--yes"]
    )
    assert result.exit_code == code, result.output
