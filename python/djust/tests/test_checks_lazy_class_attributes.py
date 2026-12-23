"""System checks read a view's class body without evaluating its lazy objects.

``settings_obj = SimpleLazyObject(load)`` is legal in a view's class body.
``isinstance``, ``inspect.isfunction`` and ``getattr`` go through the proxy, so
a check that asked them ran ``load`` during ``manage.py check`` and stopped on
its exception. Found by the nightly matrix: another test's view of this shape
was still alive when V030 walked the subclasses of ``LiveView``.
"""

import gc

import pytest
from django.core.checks import registry
from django.utils.functional import SimpleLazyObject

from djust import LiveView
from djust.checks.components import check_shadowed_view_methods
from djust.decorators import event_handler


@pytest.fixture
def lazy_view():
    """A view with lazy class attributes, and the names that were evaluated."""
    evaluated = []

    def lazy(name):
        def load():
            evaluated.append(name)
            raise RuntimeError("evaluated %s" % name)

        return SimpleLazyObject(load)

    class LazyAttributesView(LiveView):
        exposure_policy = "explicit"
        template = "<div dj-root>{{ title }}<b dj-click='rename'>{{ settings_obj }}</b></div>"
        settings_obj = lazy("settings_obj")
        title = lazy("title")
        # Shadows a public view method, and an internal one.
        skip_render = lazy("skip_render")
        _sync_state_to_rust = lazy("_sync_state_to_rust")

        @event_handler()
        def rename(self, **kwargs):
            self.title = "x"

    # The checks skip djust's own modules: this one stands for a project's.
    LazyAttributesView.__module__ = "lazyapp.views"
    yield LazyAttributesView, evaluated
    del LazyAttributesView
    gc.collect()


#: The checks that walk every member of a view's class body.
BODY_CHECKS = (
    "check_push_handler_overrides",
    "check_reserved_view_attributes",
    "check_shadowed_view_methods",
    "check_unsupplied_template_names",
    "check_undeclared_handler_state",
)


@pytest.mark.parametrize("name", BODY_CHECKS)
def test_a_check_does_not_evaluate_a_lazy_class_attribute(name, lazy_view):
    _view, evaluated = lazy_view
    checks = {c.__name__: c for c in registry.registry.get_checks()}
    checks[name](None)
    assert evaluated == []


def test_v030_still_reports_a_lazy_value_under_a_framework_name(lazy_view):
    _view, evaluated = lazy_view
    found = [m.msg for m in check_shadowed_view_methods(None) if "LazyAttributesView" in m.msg]
    assert any("skip_render" in msg for msg in found), found
    assert any("_sync_state_to_rust" in msg for msg in found), found
    assert evaluated == []


def test_the_exposure_inventory_lists_a_lazy_class_attribute_unevaluated(lazy_view):
    from djust.management._exposure_inventory import inventory_view

    view, evaluated = lazy_view
    entry = [e for e in inventory_view(view)["names"] if e["name"] == "settings_obj"]
    assert [e["kind"] for e in entry] == ["class_value"]
    assert evaluated == []
