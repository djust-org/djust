"""#4397: a page load evaluates its root template once, not twice.

The GET renders the root for the HTML (``render_page_root``), then takes the
VDOM baseline with ``render_with_diff`` from the same Rust view. The root render
now keeps its per-node output, so the baseline re-renders only the nodes whose
keys the state sync in between names, as an event turn's partial render does.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from djust import LiveView
from djust.decorators import state

rust = pytest.importorskip("djust._rust")

_MOD = __name__
CALLS: list[str] = []


class Probe:
    """Read through the raw-object fallback; counts each evaluation."""

    @property
    def value(self) -> str:
        CALLS.append("x")
        return "tick"


@pytest.fixture(autouse=True)
def _reset_calls():
    CALLS.clear()


TEMPLATE = (
    "<div dj-root><p>{{ label }}</p>{% if show %}<b>{{ n }}</b>{% endif %}"
    "<i>{{ probe.value }}</i></div>"
)


def _view(**state):
    view = rust.RustLiveView(TEMPLATE)
    view.update_state({"label": "a", "show": True, "n": 1, **state})
    view.set_raw_py_values({"probe": Probe()})
    return view


def _fresh_baseline(**state):
    return _view(**state).render_with_diff()[0]


def test_baseline_after_page_root_render_does_not_evaluate_the_template_again():
    view = _view()
    html = view.render_page_root()
    assert CALLS == ["x"]
    baseline, patches, _ = view.render_with_diff()
    assert CALLS == ["x"]
    assert patches is None
    CALLS.clear()
    assert baseline == _fresh_baseline()
    assert "tick" in html


def test_a_key_changed_in_between_is_rendered_in_the_baseline():
    view = _view()
    view.render_page_root()
    view.update_state({"label": "b", "n": 2})
    view.set_changed_keys(["label", "n"])
    baseline = view.render_with_diff()[0]
    assert ">b<" in baseline and ">2<" in baseline
    assert baseline == _fresh_baseline(label="b", n=2)


def test_plain_render_still_leaves_the_baseline_a_full_render():
    view = _view()
    view.render()
    view.render_with_diff()
    assert CALLS == ["x", "x"]


def test_page_root_render_after_a_diff_keeps_no_fragments():
    """With a tree to diff against, a later full render must not reuse them."""
    view = _view()
    view.render_with_diff()
    CALLS.clear()
    view.render_page_root()
    view.render_with_diff()
    assert CALLS == ["x", "x"]


def test_next_diff_after_the_baseline_is_unchanged():
    view = _view()
    view.render_page_root()
    view.render_with_diff()
    view.update_state({"show": False})
    view.set_changed_keys(["show"])
    _, patches, _ = view.render_with_diff()
    reference = _view()
    reference.render_with_diff()
    reference.update_state({"show": False})
    reference.set_changed_keys(["show"])
    assert patches == reference.render_with_diff()[1]


class _PageView(LiveView):
    template = TEMPLATE
    label = state("a")
    show = state(True)
    n = state(1)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["probe"] = _PROBE
        return context


_PROBE = Probe()


class _TemporaryAssignsView(_PageView):
    temporary_assigns = {"n": 0}


def _get(view_cls):
    request = RequestFactory().get("/page/")
    middleware = SessionMiddleware(lambda r: HttpResponse())
    middleware.process_request(request)
    request.user = AnonymousUser()
    response = view_cls.as_view()(request)
    middleware.process_response(request, response)
    return response


@pytest.mark.django_db(transaction=True)
@override_settings(LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_page_get_evaluates_the_root_once():
    response = _get(_PageView)
    assert response.status_code == 200
    assert b"tick" in response.content
    assert CALLS == ["x"]


@pytest.mark.django_db(transaction=True)
@override_settings(LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_temporary_assigns_keep_a_full_baseline_render():
    """``render()`` resets them between the page and the baseline."""
    response = _get(_TemporaryAssignsView)
    assert response.status_code == 200
    assert CALLS == ["x", "x"]


# --- The page shell renders around the root, not through it -----------------

from djust.mixins.template import _SHELL_ROOT_MARKER, _shell_without_root  # noqa: E402

PAGE = (
    "<!DOCTYPE html><html><head><title>{{ label }}</title></head><body>"
    "<nav>{{ probe.value }}</nav>"
    "<div dj-root><p>{{ label }}</p><i>{{ probe.value }}</i></div>"
    "<footer>end</footer></body></html>"
)


def test_shell_source_replaces_the_root_with_the_marker():
    shell = _shell_without_root(PAGE)
    assert shell is not None
    assert shell.count(_SHELL_ROOT_MARKER) == 1
    assert "dj-root" not in shell
    assert shell.startswith("<!DOCTYPE html>") and shell.endswith("</html>")


@pytest.mark.parametrize(
    "source",
    [
        '{% extends "base.html" %}{% block body %}<div dj-root>x</div>{% endblock %}',
        "{% block body %}<div dj-root>x</div>{% endblock %}",
        "<main>no root here</main>",
        "<div dj-root><p>unclosed",
    ],
)
def test_inheritance_or_no_balanced_root_keeps_the_whole_template(source):
    assert _shell_without_root(source) is None


def _templates(directory):
    from copy import deepcopy

    from django.conf import settings

    templates = deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"] = [str(directory), *templates[0].get("DIRS", [])]
    return templates


def _page_view(name):
    class _NamedPage(LiveView):
        template_name = name
        label = state("a")

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["probe"] = _PROBE
            return context

    _NamedPage.__module__ = _MOD
    return _NamedPage


@pytest.mark.django_db(transaction=True)
def test_page_get_renders_the_shell_without_evaluating_the_root(tmp_path):
    from djust.utils import clear_template_dirs_cache

    (tmp_path / "page_4397.html").write_text(PAGE)
    with override_settings(TEMPLATES=_templates(tmp_path), LIVEVIEW_ALLOWED_MODULES=[_MOD]):
        clear_template_dirs_cache()
        try:
            response = _get(_page_view("page_4397.html"))
        finally:
            clear_template_dirs_cache()
    html = response.content.decode()
    assert response.status_code == 200
    # One evaluation in the shell (<nav>) and one in the root (<i>).
    assert CALLS == ["x", "x"]
    assert _SHELL_ROOT_MARKER not in html
    assert "<nav>tick</nav>" in html and "<footer>end</footer>" in html
    assert html.count("dj-root") == 1
    assert "<i>tick</i>" in html


@pytest.mark.django_db(transaction=True)
def test_root_in_a_loop_falls_back_to_the_whole_shell(tmp_path):
    from djust.utils import clear_template_dirs_cache

    page = (
        "<html><body>{% for _ in pair %}<div dj-root><p>{{ label }}</p></div>{% endfor %}"
        "</body></html>"
    )
    (tmp_path / "loop_4397.html").write_text(page)
    with override_settings(TEMPLATES=_templates(tmp_path), LIVEVIEW_ALLOWED_MODULES=[_MOD]):
        clear_template_dirs_cache()
        try:
            view = _page_view("loop_4397.html")

            class _LoopPage(view):
                def get_context_data(self, **kwargs):
                    context = super().get_context_data(**kwargs)
                    context["pair"] = [1, 2]
                    return context

            response = _get(_LoopPage)
        finally:
            clear_template_dirs_cache()
    html = response.content.decode()
    assert response.status_code == 200
    assert _SHELL_ROOT_MARKER not in html
    assert "<p>a</p>" in html
