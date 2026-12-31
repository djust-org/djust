"""#4408: an ``{% extends %}`` page's shell renders without the root and is given
only the names it reads. #4409: the manifest and the state-name rule are kept per
class, not rebuilt for every new view instance.

#4408. The page shell was rendered from ``{% extends "page.html" %}``: the whole
page, rows included, so the whole view context was normalized, form-checked and
walked for the sidecar on every page load, then the root was cut out of the
output. The shell now cuts the root out of the CHILD source (inheritance still
resolved at render time, ``block.super`` intact) and is given only the names the
Rust dependency walk finds over the whole ``{% extends %}`` chain.

#4409. ``parameter_contract_manifest`` was cached per view instance, so the first
frame of every page load and mount rebuilt it; ``_Names`` copied every class
dictionary of the MRO three times per mount.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

import pytest
from django.test import override_settings

from djust import LiveView
from djust.decorators import event_handler
from djust.utils import clear_template_dirs_cache

rust = pytest.importorskip("djust._rust")

from djust import serialization  # noqa: E402
from djust._internal.state import automatic_state as _automatic_state  # noqa: E402
from djust._internal.transport import parameter_metadata as _parameter_metadata  # noqa: E402
from djust.mixins import template as template_mod  # noqa: E402

ROWS = 300


class _Templates:
    def __init__(self, **files: str):
        self._tmpdir = Path(tempfile.mkdtemp())
        for name, source in files.items():
            (self._tmpdir / name).write_text(source)
        self._override = None

    def __enter__(self):
        from django.conf import settings

        templates = [dict(t) for t in settings.TEMPLATES]
        templates[0] = dict(templates[0])
        templates[0]["DIRS"] = [str(self._tmpdir), *templates[0].get("DIRS", [])]
        self._override = override_settings(TEMPLATES=templates)
        self._override.enable()
        clear_template_dirs_cache()
        return self

    def __exit__(self, *exc):
        if self._override is not None:
            self._override.disable()
        clear_template_dirs_cache()
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        return False


BASE = (
    "<!DOCTYPE html><html><head><title>{% block title %}{{ parent_only }}{% endblock %}"
    "</title></head><body><nav>{{ nav_label }}</nav>{% block content %}{% endblock %}"
    "<footer>F</footer></body></html>"
)
CHILD = (
    '{% extends "base_4408.html" %}'
    "{% block title %}{{ block.super }}|{{ child_title }}{% endblock %}"
    "{% block content %}<p id='before'>{{ child_label }}</p>"
    "<div dj-root><ul>{% for r in rows %}<li>{{ r.n }}</li>{% endfor %}</ul></div>"
    "<p id='after'>{{ child_after }}</p>{% endblock %}"
)
CONTEXT = {
    "parent_only": "PARENT",
    "nav_label": "NAV",
    "child_title": "CTITLE",
    "child_label": "BEFORE",
    "child_after": "AFTER",
}


def _view_class(child: str = "child_4408.html"):
    return type(
        "ShellView4408",
        (LiveView,),
        {
            "exposure_policy": "explicit",
            "template_name": child,
            "mount": lambda self, request, **kwargs: None,
            "get_context_data": lambda self, **kwargs: {
                **CONTEXT,
                "rows": [{"n": i} for i in range(ROWS)],
            },
        },
    )


def _render(child_source: str = CHILD, base: str = BASE, **extra: str) -> str:
    with _Templates(**{"base_4408.html": base, "child_4408.html": child_source, **extra}):
        view = _view_class()()
        view.mount(None)
        view.get_template()  # sets _full_template (mirrors the GET path)
        return view.render_full_template(None)


def _counting_holds_form(monkeypatch):
    calls = []
    original = serialization.holds_form

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr("djust._internal.state.sidecar.holds_form", counted)
    return calls


def _whole_page(monkeypatch):
    """Gate off #4408: the shell renders the whole page, as before."""
    monkeypatch.setattr(template_mod, "_child_shell_without_root", lambda source: None)


def _norm(html: str) -> str:
    return re.sub(r'(content|value)="[^"]*"', r'\1="X"', html)


# --- #4408: the shell of an {% extends %} page -------------------------------


def _prepared_in_one_pass() -> bool:
    """Whether this page skips the separate shell render altogether.

    On Django 6 an ``{% extends %}`` page is planned conservatively as a possible
    authored partial root (``_needs_authenticated_partial_root``): the whole page
    is prepared in ONE evaluation from the state ``_sync_state_to_rust`` already
    synced (``prepare_authenticated_page``), so there is no second, shell-only
    pass over the context for #4408 to narrow. Derived from the planner itself,
    not from ``django.VERSION`` (#4416).
    """
    with _Templates(**{"base_4408.html": BASE, "child_4408.html": CHILD}):
        return template_mod.TemplateMixin._needs_authenticated_partial_root(
            CHILD, "child_4408.html"
        )


def test_the_shell_renders_the_same_page_without_walking_the_rows(monkeypatch):
    one_pass = _prepared_in_one_pass()
    calls = _counting_holds_form(monkeypatch)
    page = _render()
    narrowed = len(calls)

    calls.clear()
    _whole_page(monkeypatch)
    whole = _render()

    assert _norm(page) == _norm(whole)
    if one_pass:
        # No shell pass at all: nothing prepares the context a second time, so
        # neither render form-checks a row (#4416: on Django 6 the measurement
        # below has no shell walk to measure).
        assert (narrowed, len(calls)) == (0, 0)
    else:
        # The rows are the root's: the shell no longer form-checks each of them.
        assert len(calls) - narrowed >= ROWS, (narrowed, len(calls))


def test_the_page_reads_names_from_the_parent_and_through_block_super():
    page = _render()
    assert "<title>PARENT|CTITLE</title>" in page
    assert "<nav>NAV</nav>" in page
    assert "<p id='before'>BEFORE</p>" in page and "<p id='after'>AFTER</p>" in page
    assert page.count("<li>") == ROWS
    assert page.count("<footer>") == 1 and page.upper().count("<!DOCTYPE") == 1


def test_the_reads_cover_the_whole_chain():
    # Before the chain was walked, only the child's own text was read, and the
    # parent's names (and a ``block.super`` body's) were left out of the shell.
    with _Templates(**{"base_4408.html": BASE, "child_4408.html": CHILD}):
        names = template_mod._shell_reads(template_mod._child_shell_without_root(CHILD), None)
    assert names is not None
    assert {"parent_only", "nav_label", "child_title", "child_label", "child_after"} <= names
    assert "rows" not in names and "csrf_token" in names


@pytest.mark.parametrize(
    "parent_extra",
    [
        '{% include "inc_4408.html" %}',  # an include may read any name
        "{% now 'Y' %}",  # a handler without READS_ONLY_ARGS
    ],
)
def test_a_shell_that_may_read_anything_gets_the_whole_context(monkeypatch, parent_extra):
    base = BASE.replace("<footer>F</footer>", parent_extra + "<footer>F</footer>")
    with _Templates(
        **{"base_4408.html": base, "child_4408.html": CHILD, "inc_4408.html": "{{ nav_label }}"}
    ):
        assert (
            template_mod._shell_reads(template_mod._child_shell_without_root(CHILD), None) is None
        )
    page = _render(base=base, **{"inc_4408.html": "{{ nav_label }}"})
    _whole_page(monkeypatch)
    assert _norm(page) == _norm(_render(base=base, **{"inc_4408.html": "{{ nav_label }}"}))


def test_a_root_in_a_branch_not_taken_falls_back_to_the_whole_page(monkeypatch):
    child = CHILD.replace("<div dj-root>", "{% if missing %}<div dj-root>").replace(
        "</ul></div>", "</ul></div>{% endif %}"
    )
    page = _render(child)
    _whole_page(monkeypatch)
    assert _norm(page) == _norm(_render(child))
    assert "<title>PARENT|CTITLE</title>" in page


@pytest.mark.parametrize(
    "child",
    [
        # A block boundary or a load inside the root shapes the source around it.
        CHILD.replace("<ul>", "<ul>{% block inner %}{% endblock %}"),
        CHILD.replace("<ul>", "<ul>{% load static %}"),
        # A path relative to the child's own name: the shell is rendered from a string.
        CHILD.replace('"base_4408.html"', '"./base_4408.html"'),
    ],
)
def test_the_root_is_not_cut_where_the_source_around_it_would_change(child):
    assert template_mod._child_shell_without_root(child) is None


def test_client_config_declares_what_it_reads():
    from djust.template_tags.client_config import ClientConfigTagHandler

    assert ClientConfigTagHandler.READS_ONLY_ARGS is True
    assert ClientConfigTagHandler.ALSO_READS == frozenset({"request", "view"})
    assert rust.extract_context_reads("{% djust_client_config %}{{ a }}") == [
        "a",
        "request",
        "view",
    ]


# --- #4409: per-class manifest and state names ---------------------------------


class ManifestView(LiveView):
    template = "<div dj-root>{{ n }}</div>"

    @event_handler()
    def increment(self, **kwargs):
        pass


def _count_builds(monkeypatch):
    calls = []
    original = _parameter_metadata._build_handlers

    def counted(owner):
        calls.append(type(owner).__name__)
        return original(owner)

    monkeypatch.setattr(_parameter_metadata, "_build_handlers", counted)
    return calls


def test_a_new_instance_reuses_the_class_manifest(monkeypatch):
    class Fresh(ManifestView):
        pass

    calls = _count_builds(monkeypatch)
    first = _parameter_metadata.parameter_contract_manifest(Fresh())
    second_view = Fresh()
    second_view.head = second_view.get if hasattr(second_view, "get") else None  # View.setup()
    second = _parameter_metadata.parameter_contract_manifest(second_view)
    assert calls == ["Fresh"]
    assert first == second and first is not second
    first["owners"].clear()  # each caller owns its copy
    assert _parameter_metadata.parameter_contract_manifest(Fresh())["owners"]


def test_an_instance_holding_a_handler_keeps_its_own_manifest(monkeypatch):
    class Aliased(ManifestView):
        pass

    plain = _parameter_metadata.parameter_contract_manifest(Aliased())
    view = Aliased()
    view.alias = view.increment  # an instance-held handler, published under "alias"
    held = _parameter_metadata.parameter_contract_manifest(view)
    tables = lambda m: [set(t) for t in m["handlers"]]  # noqa: E731
    assert any("alias" in t for t in tables(held))
    assert not any("alias" in t for t in tables(plain))
    # And it did not leak into the class's kept manifest.
    assert _parameter_metadata.parameter_contract_manifest(Aliased()) == plain


def test_a_class_change_rebuilds_the_class_manifest():
    class Grows(ManifestView):
        pass

    before = _parameter_metadata.parameter_contract_manifest(Grows())

    @event_handler()
    def later(self, **kwargs):
        pass

    Grows.later = later
    after = _parameter_metadata.parameter_contract_manifest(Grows())
    assert any("later" in table for table in after["handlers"])
    assert not any("later" in table for table in before["handlers"])


def test_the_state_name_rule_is_built_once_per_class(monkeypatch):
    class Named(ManifestView):
        _djust_unsaved_attrs = frozenset({"scratch"})

    calls = []
    original = _automatic_state._unsaved_attrs

    def counted(cls):
        calls.append(cls)
        return original(cls)

    monkeypatch.setattr(_automatic_state, "_unsaved_attrs", counted)
    for _ in range(3):
        assert not _automatic_state._Names(Named()).application("scratch")
    assert calls == [Named]

    Named._djust_unsaved_attrs = frozenset({"other"})  # a class change is seen
    names = _automatic_state._Names(Named())
    assert names.application("scratch") and not names.application("other")
    assert len(calls) == 2
