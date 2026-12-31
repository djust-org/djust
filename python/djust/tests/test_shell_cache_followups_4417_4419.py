"""Follow-ups to the #4408 page-shell cut (review of PR #4410).

#4417. ``_shell_reads`` parsed the child shell and walked its ``{% extends %}``
chain on every page load. It is now kept per shell source, template name and
dirs while ``DEBUG`` is off, and forgotten with the other template caches.

#4418. The named-partial early return of ``_build_template_from_name`` left a
``_shell_child_source`` from an earlier build on the view.

#4419. The page-shell source caches were read with ``in`` then ``[]``: on the
free-threaded build another thread's ``.clear()`` between the two raised
``KeyError``. The plain and ``{% extends %}`` child entries also shared one cap.
"""

from __future__ import annotations

import pytest
from django.test import override_settings

rust = pytest.importorskip("djust._rust")

from djust import _rust  # noqa: E402
from djust.mixins import jit as jit_mod  # noqa: E402
from djust.mixins import template as template_mod  # noqa: E402

PLAIN = "<html><body><nav>{{ nav }}</nav><div dj-root>{{ x }}</div></body></html>"
CHILD = '{% extends "base.html" %}{% block content %}<div dj-root>{{ x }}</div>{% endblock %}'


class _ClearedBetweenCheckAndRead(dict):
    """A cache whose entry vanishes between ``in`` and ``[]``, as when another
    thread clears it on the free-threaded build."""

    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        raise KeyError(key)


# --- #4419 --------------------------------------------------------------------


def test_the_plain_shell_cache_is_read_in_one_lookup(monkeypatch):
    monkeypatch.setattr(template_mod, "_SHELL_SOURCES", _ClearedBetweenCheckAndRead())
    shell = template_mod._shell_without_root(PLAIN)
    assert shell is not None and template_mod._SHELL_ROOT_MARKER in shell


def test_the_child_shell_cache_is_read_in_one_lookup(monkeypatch):
    monkeypatch.setattr(template_mod, "_CHILD_SHELL_SOURCES", _ClearedBetweenCheckAndRead())
    shell = template_mod._child_shell_without_root(CHILD)
    assert shell is not None and template_mod._SHELL_ROOT_MARKER in shell


def test_a_cached_none_is_served_from_the_cache(monkeypatch):
    monkeypatch.setattr(template_mod, "_SHELL_SOURCES", {})
    source = "<html>no root here</html>"
    assert template_mod._shell_without_root(source) is None
    assert template_mod._SHELL_SOURCES == {source: None}
    monkeypatch.setattr(template_mod, "_mask_template_comments", _must_not_run)
    assert template_mod._shell_without_root(source) is None


def _must_not_run(*args, **kwargs):
    raise AssertionError("computed again instead of read from the cache")


def test_plain_pages_do_not_evict_child_shells(monkeypatch):
    monkeypatch.setattr(template_mod, "_SHELL_SOURCES", {})
    monkeypatch.setattr(template_mod, "_CHILD_SHELL_SOURCES", {})
    child = template_mod._child_shell_without_root(CHILD)
    for i in range(template_mod._SHELL_SOURCES_MAX + 1):
        template_mod._shell_without_root(PLAIN.replace("{{ nav }}", "{{ nav%d }}" % i))
    assert template_mod._CHILD_SHELL_SOURCES == {CHILD: child}


# --- #4418 --------------------------------------------------------------------


def test_the_named_partial_return_resets_the_shell_child_source(monkeypatch):
    import django
    from django.template import loader

    from djust._internal.render import named_partials as _named_partials
    from djust import LiveView

    class _Source:
        source = "{% partialdef row %}<div dj-root>{{ x }}</div>{% endpartialdef %}"

    class _Template:
        template = _Source()

        class backend:
            @staticmethod
            def get_template(name):
                return _Template()

    monkeypatch.setattr(django, "VERSION", (6, 0, 0, "final", 0))
    monkeypatch.setattr(loader, "get_template", lambda name: _Template())
    monkeypatch.setattr(
        _named_partials, "selected_partial_source", lambda source, base, partial: "PARTIAL"
    )

    view_class = type("PartialView4418", (LiveView,), {"template_name": "page_4418.html#row"})
    view = view_class()
    view._shell_child_source = "{% extends 'stale.html' %}<div dj-root></div>"

    assert view._build_template_from_name() == "PARTIAL"
    assert view._shell_child_source is None
    assert view._named_partial_jit_source == "PARTIAL"


# --- #4417 --------------------------------------------------------------------


@pytest.fixture
def counted_extract(monkeypatch):
    calls = []
    original = _rust.extract_context_reads

    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(_rust, "extract_context_reads", counted)
    jit_mod._shell_reads_cache.clear()
    yield calls
    jit_mod._shell_reads_cache.clear()


SHELL = "<html><body>{{ nav }}" + "<!--marker-->" + "{{ footer }}</body></html>"


@override_settings(DEBUG=False)
def test_the_shell_reads_are_kept_while_debug_is_off(counted_extract):
    first = template_mod._shell_reads(SHELL, "page_4417.html")
    second = template_mod._shell_reads(SHELL, "page_4417.html")
    assert first == second
    assert {"nav", "footer", "csrf_token"} <= first
    assert len(counted_extract) == 1


@override_settings(DEBUG=False)
def test_a_whole_context_answer_is_kept_too(counted_extract):
    shell = '<html>{% include "x.html" %}</html>'
    assert template_mod._shell_reads(shell) is None
    assert template_mod._shell_reads(shell) is None
    assert len(counted_extract) == 1


@override_settings(DEBUG=True)
def test_the_shell_reads_are_listed_again_while_debug_is_on(counted_extract):
    template_mod._shell_reads(SHELL, "page_4417.html")
    template_mod._shell_reads(SHELL, "page_4417.html")
    assert len(counted_extract) == 2
    assert not jit_mod._shell_reads_cache


@override_settings(DEBUG=False)
def test_clearing_the_template_caches_forgets_the_shell_reads(counted_extract):
    template_mod._shell_reads(SHELL, "page_4417.html")
    jit_mod.clear_template_source_caches()
    template_mod._shell_reads(SHELL, "page_4417.html")
    assert len(counted_extract) == 2


@override_settings(DEBUG=False)
def test_a_failed_listing_is_not_kept(monkeypatch):
    jit_mod._shell_reads_cache.clear()
    calls = []

    def failing(*args):
        calls.append(args)
        raise ValueError("Template parsing error")

    monkeypatch.setattr(_rust, "extract_context_reads", failing)
    assert template_mod._shell_reads(SHELL) is None
    assert template_mod._shell_reads(SHELL) is None
    assert len(calls) == 2
    assert not jit_mod._shell_reads_cache
