"""Architectural invariants for djust 2.0 GA core refactoring (#4530).

Verifies the three GA-16 deliverables:
1. ``LiveView`` MRO de-congestion (25 -> 10 bases, 26 -> 13 MRO) while
   preserving exact method/descriptor identity across all consolidated mixins.
2. Cohesive internal subpackage organization under ``djust._internal``
   (``exposure``, ``render``, ``state``, ``transport``) with transparent
   legacy ``djust._<module>`` aliasing and monkeypatch identity.
3. Monolithic module decomposition of ``serialization.py``, ``websocket.py``,
   ``runtime.py``, and ``components/templatetags/djust_components.py`` with
   ``SplitFacadeModule`` monkeypatch propagation and file-size ceilings.
"""

from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path

import pytest

import djust
from djust import LiveView
from djust._context_provider import ContextProviderMixin
from djust.mixins import (
    AsyncWorkMixin,
    CommandsMixin,
    ComponentMixin,
    ContextMixin,
    FlashMixin,
    HandlerMixin,
    JITMixin,
    LayoutMixin,
    ModelBindingMixin,
    NavigationMixin,
    NotificationMixin,
    PageMetadataMixin,
    PostProcessingMixin,
    PushEventMixin,
    RequestMixin,
    RustBridgeMixin,
    ServerPushMixin,
    StreamsMixin,
    TemplateMixin,
    ViewCompositionMixin,
    ViewEffectsMixin,
    ViewRealtimeMixin,
    WaiterMixin,
)
from djust.mixins.activity import ActivityMixin
from djust.mixins.sticky import StickyChildRegistry
from djust.streaming import StreamingMixin

PKG = Path(djust.__file__).resolve().parent


class TestLiveViewMRODecongestion:
    """Deliverable 1: slim LiveView MRO without breaking public APIs."""

    def test_mro_and_base_count_reduced(self):
        # Pre-GA-16: 25 direct bases, 26-class MRO.
        assert len(LiveView.__bases__) <= 10, (
            f"LiveView direct bases regrew to {len(LiveView.__bases__)}: {LiveView.__bases__}"
        )
        assert len(LiveView.__mro__) <= 13, (
            f"LiveView MRO regrew to {len(LiveView.__mro__)}: {LiveView.__mro__}"
        )

    def test_core_bases_remain_in_mro(self):
        mro = set(LiveView.__mro__)
        for base in (
            TemplateMixin,
            JITMixin,
            ContextMixin,
            RustBridgeMixin,
            RequestMixin,
            AsyncWorkMixin,
            CommandsMixin,
            ViewEffectsMixin,
            ViewRealtimeMixin,
            ViewCompositionMixin,
        ):
            assert base in mro, f"{base.__name__} missing from LiveView.__mro__"
            assert issubclass(LiveView, base)

    @pytest.mark.parametrize(
        "source_mixin,attr",
        [
            # ViewEffectsMixin
            (PushEventMixin, "push_event"),
            (NavigationMixin, "live_redirect"),
            (NavigationMixin, "live_patch"),
            (FlashMixin, "put_flash"),
            (FlashMixin, "clear_flash"),
            (PageMetadataMixin, "page_title"),
            (LayoutMixin, "set_layout"),
            (NotificationMixin, "listen"),
            # ViewRealtimeMixin
            (StreamsMixin, "stream"),
            (StreamingMixin, "push_state"),
            (ServerPushMixin, "server_push"),
            (WaiterMixin, "wait_for_event"),
            (ActivityMixin, "set_activity_visible"),
            # ViewCompositionMixin
            (ContextProviderMixin, "provide_context"),
            (ComponentMixin, "handle_component_event"),
            (HandlerMixin, "_extract_handler_metadata"),
            (PostProcessingMixin, "get_debug_info"),
            (ModelBindingMixin, "update_model"),
            (StickyChildRegistry, "_on_sticky_update"),
        ],
    )
    def test_composed_mixin_descriptor_identity_preserved(self, source_mixin, attr):
        """Every composed method/property keeps exact object identity with its source mixin."""
        source_desc = source_mixin.__dict__[attr]
        # Walk LiveView MRO to find the raw descriptor on the owning class
        for cls in LiveView.__mro__:
            if attr in cls.__dict__:
                assert cls.__dict__[attr] is source_desc, (
                    f"LiveView.{attr} does not preserve descriptor identity from "
                    f"{source_mixin.__name__}.{attr}"
                )
                return
        pytest.fail(f"LiveView missing composed attribute {attr!r} from {source_mixin.__name__}")

    def test_liveview_instance_initializes_consolidated_state(self):
        class DemoView(LiveView):
            template = "<div>ok</div>"

        view = DemoView()
        assert view._page_title == ""
        assert view._page_meta == {}
        assert view._ws_consumer is None
        assert view._stream_batch == {}
        assert view._waiters == {}


class TestInternalSubpackageOrganization:
    """Deliverable 2: cohesive djust._internal subpackages with legacy aliasing."""

    def test_top_level_private_module_count_reduced(self):
        # Pre-GA-16: 88 top-level _*.py modules (excluding __init__/__main__).
        private_top = [
            p.name for p in PKG.glob("_*.py") if p.name not in {"__init__.py", "__main__.py"}
        ]
        assert len(private_top) <= 20, (
            f"Top-level private _*.py count regrew to {len(private_top)}: {sorted(private_top)}"
        )

    def test_internal_subpackages_exist_and_populated(self):
        for subpkg in ("exposure", "render", "state", "transport"):
            sub_dir = PKG / "_internal" / subpkg
            assert sub_dir.is_dir(), f"Missing djust._internal.{subpkg}"
            modules = [p for p in sub_dir.glob("*.py") if p.name != "__init__.py"]
            assert len(modules) >= 8, f"djust._internal.{subpkg} unexpectedly sparse: {modules}"

    def test_legacy_internal_aliases_resolve_to_exact_canonical_modules(self):
        aliases = djust._INTERNAL_MODULE_ALIASES
        assert len(aliases) >= 70
        for legacy_full, canonical in aliases.items():
            legacy_mod = importlib.import_module(legacy_full)
            canonical_mod = importlib.import_module(canonical)
            assert legacy_mod is canonical_mod, (
                f"{legacy_full} resolved to a different module object than {canonical}"
            )
            assert sys.modules[legacy_full] is sys.modules[canonical]

    def test_legacy_attribute_import_and_monkeypatch_identity(self, monkeypatch):
        from djust import _exposure
        from djust._internal.exposure import core as exposure_core

        assert _exposure is exposure_core

        sentinel = object()
        monkeypatch.setattr("djust._exposure._GA16_TEST_SENTINEL", sentinel, raising=False)
        assert getattr(exposure_core, "_GA16_TEST_SENTINEL", None) is sentinel

    def test_moved_modules_preserve_legacy_logger_names(self):
        from djust._internal.state import automatic_state
        from djust._internal.transport import child_lifecycle

        assert isinstance(child_lifecycle.logger, logging.Logger)
        assert child_lifecycle.logger.name == "djust._child_lifecycle"
        assert automatic_state.logger.name == "djust.automatic_state"


class TestMonolithicModuleDecomposition:
    """Deliverable 3: focused modules behind SplitFacadeModule facades."""

    @pytest.mark.parametrize(
        "rel_path,max_lines",
        [
            # Pre-GA-16 sizes: 5,164 / 6,520 / 9,261 / 10,512 lines.
            ("serialization.py", 400),
            ("websocket.py", 3600),
            ("runtime.py", 4600),
            ("components/templatetags/djust_components.py", 500),
        ],
    )
    def test_decomposed_facade_file_size_ceilings(self, rel_path, max_lines):
        line_count = len((PKG / rel_path).read_text(encoding="utf-8").splitlines())
        assert line_count <= max_lines, (
            f"python/djust/{rel_path} grew to {line_count} lines (ceiling: {max_lines})"
        )

    def test_serialization_facade_monkeypatch_propagates(self, monkeypatch):
        import djust.serialization as ser
        from djust._internal.state import normalizer

        original = normalizer.normalize_django_value
        sentinel = lambda v, **kw: ("patched", v)  # noqa: E731
        monkeypatch.setattr(ser, "normalize_django_value", sentinel)
        assert normalizer.normalize_django_value is sentinel
        monkeypatch.undo()
        assert normalizer.normalize_django_value is original
        assert ser.normalize_django_value is original

    def test_runtime_facade_monkeypatch_propagates(self, monkeypatch):
        import djust.runtime as rt
        from djust._internal.transport import save_executor

        original = save_executor.EVENT_STATE_SAVE_TIMEOUT_S
        monkeypatch.setattr(rt, "EVENT_STATE_SAVE_TIMEOUT_S", 99.5)
        assert save_executor.EVENT_STATE_SAVE_TIMEOUT_S == 99.5
        monkeypatch.undo()
        assert save_executor.EVENT_STATE_SAVE_TIMEOUT_S == original

    def test_websocket_facade_monkeypatch_propagates(self, monkeypatch):
        import djust.websocket as ws
        from djust._internal.transport import ws_helpers, ws_push

        original = ws_helpers._presence_clock
        fake_clock = lambda: 12345.0  # noqa: E731
        monkeypatch.setattr(ws, "_presence_clock", fake_clock)
        assert ws_helpers._presence_clock is fake_clock
        assert ws_push._presence_clock is fake_clock
        monkeypatch.undo()
        assert ws_helpers._presence_clock is original
        assert ws_push._presence_clock is original

    def test_component_tags_facade_reexports_all_split_families(self):
        import djust.components.templatetags.djust_components as dc

        for sym in (
            "register",
            "avatar",
            "icon",
            "render_modal",
            "TooltipNode",
            "otp_input",
            "toggle_group",
            "rich_select",
            "render_theme_toggle",
            "render_filter_bar",
            "render_dropdown_menu",
            "FormArrayNode",
        ):
            assert hasattr(dc, sym), f"djust_components missing re-export {sym!r}"
