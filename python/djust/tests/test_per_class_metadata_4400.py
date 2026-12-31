"""#4400: per-class metadata is computed once per class, not on every page load.

Each cache below is keyed on the class and re-checked against its dictionaries
(``ClassSnapshot.fresh``), so a change to the class is seen on the next use;
only what an instance can shadow is read from the instance again.
"""

from __future__ import annotations

import pytest
from django.test import override_settings

from djust import LiveView, runtime, state
from djust._internal.transport.client_chunks import client_bundle_urls
from djust._internal.exposure.core import ExposureConfigurationError
from djust._internal.transport.parameter_metadata import _event_methods, published_handlers
from djust._internal.transport.params_form import _refuse_removed_configuration
from djust.decorators import event_handler


def _view_class():
    class View(LiveView):
        template = "<div dj-root>{{ n }}</div>"
        n = state(0)

        @event_handler()
        def bump(self, by: int = 1):
            self.n += by

    return View


class TestDecoratorMetadata:
    def test_is_kept_per_class_and_follows_a_class_change(self):
        View = _view_class()
        first = dict(runtime._public_decorator_metadata(View()))
        assert "bump" in first

        @event_handler()
        def added(self):
            pass

        View.added = added
        assert "added" in dict(runtime._public_decorator_metadata(View()))

    def test_an_instance_attribute_shadowing_a_handler_is_read_from_the_instance(self):
        View = _view_class()
        view = View()
        view.__dict__["bump"] = None  # shadows the class's handler on this instance
        assert "bump" not in dict(runtime._public_decorator_metadata(view))
        assert "bump" in dict(runtime._public_decorator_metadata(View()))

    def test_the_class_scan_runs_once(self, monkeypatch):
        View = _view_class()
        calls = []
        original = runtime._class_decorator_metadata

        def counting(cls):
            calls.append(cls)
            return original(cls)

        monkeypatch.setattr(
            "djust._internal.transport.component_scope._class_decorator_metadata", counting
        )
        for _ in range(3):
            runtime._public_decorator_metadata(View())
        assert calls == [View]


class TestRemovedConfiguration:
    def test_a_reserved_state_name_added_after_a_passing_check_is_refused(self):
        View = _view_class()
        _refuse_removed_configuration(View())  # passes, and is remembered
        View.template_name = state("x")  # a reserved name, set after class creation
        with pytest.raises(ExposureConfigurationError):
            _refuse_removed_configuration(View())

    def test_a_plain_component_added_after_a_passing_check_is_refused(self):
        from djust.components.base import Component

        class Plain(Component):
            def render(self):
                return ""

        View = _view_class()
        _refuse_removed_configuration(View())
        View.shared = Plain()
        with pytest.raises(ExposureConfigurationError):
            _refuse_removed_configuration(View())

    def test_each_refusal_is_a_new_error(self):
        View = _view_class()
        View.template_name = state("x")
        errors = []
        for _ in range(2):
            with pytest.raises(ExposureConfigurationError) as info:
                _refuse_removed_configuration(View())
            errors.append(info.value)
        assert errors[0] is not errors[1]


class TestHandlerDiscovery:
    def test_an_instance_held_handler_is_still_found(self):
        View = _view_class()
        view = View()

        @event_handler()
        def on_instance(self):
            pass

        view.__dict__["n_handler"] = on_instance.__get__(view, View)
        assert "n_handler" in _event_methods(view)
        assert "bump" in _event_methods(view)

    def test_a_handler_added_to_the_class_is_published(self):
        View = _view_class()
        before = set(published_handlers(View()))
        assert "bump" in before and "later" not in before

        @event_handler()
        def later(self):
            pass

        View.later = later
        assert set(published_handlers(View())) == before | {"later"}


class TestBundleUrls:
    @override_settings(DEBUG=False, STATIC_URL="/a/")
    def test_kept_and_forgotten_when_a_setting_changes(self):
        bundle, chunks = client_bundle_urls()
        assert bundle.startswith("/a/")
        chunks["uploads"] = "mutated"  # the caller's copy, never the kept one
        assert client_bundle_urls()[1]["uploads"] != "mutated"
        with override_settings(STATIC_URL="/b/"):
            assert client_bundle_urls()[0].startswith("/b/")
        assert client_bundle_urls()[0].startswith("/a/")

    @override_settings(DEBUG=True, STATIC_URL="/a/")
    def test_not_kept_under_debug(self, monkeypatch):
        from djust._internal.transport import client_chunks as _client_chunks

        client_bundle_urls()
        calls = []
        original = _client_chunks.static_url
        monkeypatch.setattr(
            _client_chunks, "static_url", lambda path: calls.append(path) or original(path)
        )
        client_bundle_urls()
        assert calls


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_a_page_load_looks_its_template_up_once(client, monkeypatch):
    from django.template import engine

    names = []
    original = engine.Engine.get_template

    def counting(self, name):
        names.append(name)
        return original(self, name)

    monkeypatch.setattr(engine.Engine, "get_template", counting)
    client.get("/tests/cache/")  # warm the per-class caches
    names.clear()
    response = client.get("/tests/cache/")
    assert response.status_code == 200
    assert names.count("tests/cache_test.html") == 1
