"""Tests for scripts/check-handler-contracts.py — #1290."""

import pathlib
import subprocess
import sys
import tempfile
import textwrap

import pytest


def _write_file(directory, name, content):
    p = directory / name
    p.write_text(textwrap.dedent(content))
    return p


_SELF = pathlib.Path(__file__).resolve()
_LINTER = _SELF.parents[1] / "scripts" / "check-handler-contracts.py"


def _run(*, tag_files, handler_files, mixin_dir=None):
    """Run the linter via subprocess with given fixture files.

    Returns (exit_code, stdout).
    """
    args = [sys.executable, str(_LINTER)]
    for tf in tag_files:
        args.extend(["--tag-files", str(tf)])
    if mixin_dir is not None:
        args.extend(["--mixin-dir", str(mixin_dir)])
    else:
        # Point mixin-dir at an empty temp directory so we don't pick
        # up the real mixins during fixture tests.
        args.extend(["--mixin-dir", str(tag_files[0].parent)])
    for hf in handler_files:
        args.extend(["--component-files", str(hf)])
    result = subprocess.run(args, capture_output=True, text=True)
    return result.returncode, result.stdout


class TestHandlerContractsLinter:
    """Core checks for the handler-contracts cross-reference linter."""

    def test_all_matched_passes(self):
        """Exit 0 when every emit default has a matching handler."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def data_table(
                    sort_event="on_table_sort",
                    prev_event="on_table_prev",
                ):
                    pass
            """,
            )
            mixin = _write_file(
                d,
                "mixins.py",
                """
                def on_table_sort(self):
                    pass
                def on_table_prev(self):
                    pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[mixin])
            assert exit_code == 0, f"expected exit 0, got {exit_code}: {stdout}"
            assert "OK" in stdout
            assert "2" in stdout  # 2 emit defaults

    def test_mismatch_fails(self):
        """Exit 1 when an emit default has no matching handler."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def data_table(
                    sort_event="on_table_sort",
                    prev_event="stale_event_name",
                ):
                    pass
            """,
            )
            mixin = _write_file(
                d,
                "mixins.py",
                """
                def on_table_sort(self):
                    pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[mixin])
            assert exit_code == 1, f"expected exit 1, got {exit_code}: {stdout}"
            assert "stale_event_name" in stdout

    def test_mismatch_not_silenced_by_unrelated_whitelist(self):
        """Mismatch is flagged even when app-level events are whitelisted."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def data_table(
                    sort_event="on_table_sort",
                    prev_event="broken_handler",
                ):
                    pass
            """,
            )
            mixin = _write_file(
                d,
                "mixins.py",
                """
                def on_table_sort(self):
                    pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[mixin])
            assert exit_code == 1, f"expected exit 1, got {exit_code}: {stdout}"
            assert "broken_handler" in stdout

    def test_empty_inputs(self):
        """No emit defaults and no handlers = clean pass."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def empty_tag():
                    pass
            """,
            )
            empty = _write_file(
                d,
                "empty.py",
                """
                pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[empty])
            assert exit_code == 0, f"expected exit 0, got {exit_code}: {stdout}"
            assert "0" in stdout

    def test_kwonly_event_defaults(self):
        """Keyword-only args with _event suffixes are also checked."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def toast(*, dismiss_event="dismiss_toast"):
                    pass
            """,
            )
            mixin = _write_file(
                d,
                "mixins.py",
                """
                def dismiss_toast(self):
                    pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[mixin])
            assert exit_code == 0, f"expected exit 0, got {exit_code}: {stdout}"

    def test_multiple_tag_files_aggregated(self):
        """Emit defaults from multiple tag files are all checked."""
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag1 = _write_file(
                d,
                "tags_a.py",
                """
                def comp1(click_event="on_click"):
                    pass
            """,
            )
            tag2 = _write_file(
                d,
                "tags_b.py",
                """
                def comp2(toggle_event="on_toggle"):
                    pass
            """,
            )
            mixin = _write_file(
                d,
                "mixins.py",
                """
                def on_click(self): pass
                def on_toggle(self): pass
            """,
            )
            exit_code, stdout = _run(tag_files=[tag1, tag2], handler_files=[mixin])
            assert exit_code == 0, f"expected exit 0, got {exit_code}: {stdout}"
            assert "2" in stdout

    @pytest.mark.slow
    def test_real_codebase_passes(self):
        """Smoke test: the real codebase passes the linter with no args."""
        result = subprocess.run(
            [sys.executable, str(_LINTER)],
            capture_output=True,
            text=True,
            cwd=str(_SELF.parents[1]),
        )
        assert result.returncode == 0, f"real codebase must pass: {result.stdout}{result.stderr}"


class TestKwGetDefaultsAndDescriptorMeta:
    """#4037: block tags read defaults with ``kw.get``; descriptors answer
    events through ``class Meta`` (``event`` / ``events``) and methods."""

    def test_kw_get_default_is_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def render(kw):
                    close_event = kw.get("close_event", "close_thing")
            """,
            )
            other = _write_file(d, "other.py", "def unrelated(self): pass\n")
            exit_code, stdout = _run(tag_files=[tag], handler_files=[other])
            assert exit_code == 1, stdout
            assert "close_thing" in stdout

    def test_meta_event_and_events_answer_a_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def render(kw):
                    a = kw.get("close_event", "close_thing")
                    b = kw.get("event", "toggle_thing")
            """,
            )
            descriptor = _write_file(
                d,
                "thing.py",
                """
                class Thing:
                    class Meta:
                        event = "toggle_thing"
                        events = ("close_thing",)
            """,
            )
            exit_code, stdout = _run(tag_files=[tag], handler_files=[descriptor])
            assert exit_code == 0, stdout

    def test_real_modal_and_sheet_defaults_are_framework_answered(self):
        """The real scan sees the modal / sheet / carousel defaults and they
        are answered by the descriptors, not the app-level list."""
        sys.path.insert(0, str(_LINTER.parent))
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location("_chc", _LINTER)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            sys.path.pop(0)
        root = _SELF.parents[1]
        _tt = root / "python/djust/components/templatetags"
        defaults = {}
        for f in (
            _tt / "djust_components.py",
            _tt / "_core_helpers.py",
            _tt / "_overlays.py",
            _tt / "_inputs.py",
            _tt / "_layout.py",
            _tt / "_data_display.py",
            _tt / "_workflows.py",
        ):
            for name, sites in mod.extract_event_defaults(f).items():
                defaults.setdefault(name, []).extend(sites)
        # #4331: the native handlers hold the defaults of the tags they now render alone.
        for name, sites in mod.extract_event_defaults(
            root / "python/djust/components/rust_handlers.py"
        ).items():
            defaults.setdefault(name, []).extend(sites)
        handlers = set()
        for f in sorted((root / "python/djust/components/descriptors").glob("*.py")):
            handlers |= mod.extract_handler_names(f)
        for name in ("close_modal", "close_sheet", "carousel_prev", "carousel_next", "carousel_go"):
            assert name in defaults, name
            assert name in handlers, name
            assert name not in mod._APP_LEVEL_EVENTS, name


def _load_linter():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_chc_4126", _LINTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestUiStateEvents4126:
    """#4126: no UI-state default of the listed tags is an app action."""

    UI_STATE = (
        "close_lightbox",
        "lightbox_navigate",
        "close_palette",
        "close_export",
        "dismiss_announcement",
        "toggle_nav",
        "toggle_expand",
        "toggle_preview",
        "toggle_list",
        "set_step",
    )

    def _scan(self):
        mod = _load_linter()
        root = _SELF.parents[1]
        _tt = root / "python/djust/components/templatetags"
        defaults = {}
        for f in (
            _tt / "djust_components.py",
            _tt / "_core_helpers.py",
            _tt / "_overlays.py",
            _tt / "_inputs.py",
            _tt / "_layout.py",
            _tt / "_data_display.py",
            _tt / "_workflows.py",
        ):
            for name, sites in mod.extract_event_defaults(f).items():
                defaults.setdefault(name, []).extend(sites)
        # #4331: the native handlers hold the defaults of the tags they now render alone.
        for name, sites in mod.extract_event_defaults(
            root / "python/djust/components/rust_handlers.py"
        ).items():
            defaults.setdefault(name, []).extend(sites)
        handlers = set()
        for f in sorted((root / "python/djust/components/descriptors").glob("*.py")):
            handlers |= mod.extract_handler_names(f)
        return mod, defaults, handlers

    def test_ui_state_defaults_are_answered_by_descriptors(self):
        mod, defaults, handlers = self._scan()
        for name in self.UI_STATE:
            assert name in defaults, name
            assert name in handlers, name
            assert name not in mod._APP_LEVEL_EVENTS, name

    def test_events_never_sent_to_the_view_are_not_scanned(self):
        """``stream_event`` / ``loading_event`` are pushed by the server and
        ``active_event`` is a browser event: none needs a handler."""
        mod, defaults, _ = self._scan()
        for name in (
            "stream_chunk",
            "data_loaded",
            "section_changed",
            "new_message",
            "counter_update",
        ):
            assert name not in defaults, name
            assert name not in mod._APP_LEVEL_EVENTS, name

    def test_a_pushed_event_argument_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            tag = _write_file(
                d,
                "tags.py",
                """
                def render(kw):
                    a = kw.get("stream_event", "pushed_thing")
                    b = kw.get("active_event", "browser_thing")

                def tag(loading_event="loaded_thing"):
                    pass
            """,
            )
            other = _write_file(d, "other.py", "def unrelated(self): pass\n")
            exit_code, stdout = _run(tag_files=[tag], handler_files=[other])
            assert exit_code == 0, stdout

    def test_app_actions_of_those_tags_stay_app_level(self):
        mod, defaults, handlers = self._scan()
        for name in ("accept_cookies", "palette_search"):
            assert name in defaults, name
            assert name not in handlers, name
            assert name in mod._APP_LEVEL_EVENTS, name


class TestUiStateEvents4134(TestUiStateEvents4126):
    """#4134: the last nine UI-state defaults are answered by descriptors, while
    what a menu item, a tree selection, a picked date or a notification does
    stays the application's."""

    UI_STATE = (
        "toggle_menu",
        "toggle_sidebar",
        "toggle_notifications",
        "toggle_split_menu",
        "tree_expand",
        "dismiss_alert",
        "dismiss_toast",
        "date_prev_month",
        "date_next_month",
    )

    def test_app_actions_of_those_tags_stay_app_level(self):
        mod, defaults, handlers = self._scan()
        for name in (
            "date_select",
            "tree_select",
            "mark_notification_read",
            "clear_notifications",
            "mark_read",
        ):
            assert name in defaults, name
            assert name not in handlers, name
            assert name in mod._APP_LEVEL_EVENTS, name
