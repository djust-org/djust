"""The JIT finds the paths a template reads, wherever it reads them.

Reported downstream (Point Guard, djust 1.3.0rc11):

- N-33: no path for a variable read only inside ``{% tabs %}…{% tab %}``. A
  raw-block tag hands its body to Python as source, so the extractor's AST had
  no nodes for it, and a ``list[Model]`` read only in a tab was serialized with
  every column and none of its annotations.
- N-34: an inline ``template`` string (and a file template with no
  ``{% extends %}``, once ``get_template()`` has run) was not given its
  ``{% include %}`` partials, so a variable read only in a partial had no path.
- N-36: no public way to hand a template a non-model object by the paths it
  reads. ``template_paths()`` and ``serialize_for_template()`` are that way.
"""

from dataclasses import dataclass, field
from typing import List

import pytest
from django.contrib.auth.models import User

from djust import LiveView
from djust._rust import extract_template_variables
from djust.testing import LiveViewTestClient
from djust.utils import clear_template_dirs_cache

TABS = (
    "{% load djust_components %}"
    '{% tabs id="t" %}'
    '{% tab id="a" label="A" %}'
    "{% for r in rows %}{{ r.username }}{% endfor %}"
    "{% endtab %}"
    "{% endtabs %}"
)


# ---------------------------------------------------------------------------
# N-33: raw-block tag bodies
# ---------------------------------------------------------------------------


def test_paths_inside_tabs_are_extracted():
    found = extract_template_variables(TABS)
    assert found["rows"] == ["username"]


def test_paths_inside_tabs_inside_a_loop_reach_the_iterable():
    src = (
        "{% load djust_components %}{% for g in groups %}"
        '{% tabs id="t" %}{% tab id="a" label="A" %}{{ g.title }}{% endtab %}{% endtabs %}'
        "{% endfor %}"
    )
    assert extract_template_variables(src)["groups"] == ["title"]


def test_tab_arguments_inside_tabs_count():
    src = (
        "{% load djust_components %}"
        '{% tabs id="t" active=current %}{% tab id="a" label=label_a %}x{% endtab %}{% endtabs %}'
    )
    found = extract_template_variables(src)
    assert "current" in found
    assert "label_a" in found


def test_a_raw_body_that_does_not_parse_alone_contributes_nothing():
    src = (
        "{% load i18n %}{% blocktranslate count n=items|length %}one {{ thing.name }}"
        "{% plural %}{{ n }} things{% endblocktranslate %}{{ other.x }}"
    )
    found = extract_template_variables(src)
    assert found["other"] == ["x"]
    assert "items" in found


class TabsView(LiveView):
    exposure_policy = "explicit"
    template = '<div dj-root dj-view="tests.TabsView">' + TABS + "</div>"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["rows"] = User.objects.filter(username__startswith="n33-").order_by("username")
        return ctx


@pytest.mark.django_db
def test_a_model_list_read_only_in_a_tab_is_serialized_by_its_paths():
    User.objects.create(username="n33-ada", first_name="Ada", email="ada@example.com")
    client = LiveViewTestClient(TabsView)
    client.mount()
    client.render()

    rows = client.rendered_state()["rows"]

    assert [row["username"] for row in rows] == ["n33-ada"]
    assert "email" not in rows[0]
    assert "first_name" not in rows[0]


# ---------------------------------------------------------------------------
# N-34: includes of an inline template / a file template without extends
# ---------------------------------------------------------------------------


@pytest.fixture
def partial_dir(tmp_path, settings):
    (tmp_path / "jit_paths").mkdir()
    (tmp_path / "jit_paths" / "_rows.html").write_text(
        "{% for r in rows %}<i>{{ r.username }}</i>{% endfor %}"
    )
    (tmp_path / "jit_paths" / "page.html").write_text(
        '<div dj-root dj-view="tests.FileView">{% include "jit_paths/_rows.html" %}</div>'
    )
    templates = [dict(t) for t in settings.TEMPLATES]
    templates[0] = {**templates[0], "DIRS": [str(tmp_path), *templates[0].get("DIRS", [])]}
    settings.TEMPLATES = templates
    clear_template_dirs_cache()
    yield tmp_path
    clear_template_dirs_cache()


class InlineView(LiveView):
    exposure_policy = "explicit"
    template = '<div dj-root dj-view="tests.InlineView">{% include "jit_paths/_rows.html" %}</div>'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["rows"] = User.objects.filter(username__startswith="n33-").order_by("username")
        return ctx


class FileView(LiveView):
    exposure_policy = "explicit"
    template_name = "jit_paths/page.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["rows"] = User.objects.filter(username__startswith="n33-").order_by("username")
        return ctx


def test_inline_template_includes_are_inlined_for_extraction(partial_dir):
    content = InlineView()._get_template_content()
    assert "{{ r.username }}" in content
    assert extract_template_variables(content)["rows"] == ["username"]


def test_file_template_without_extends_includes_are_inlined(partial_dir):
    view = FileView()
    view.get_template()  # sets _full_template to the file's own source
    assert view._full_template and "{% include" in view._full_template
    assert "{{ r.username }}" in view._get_template_content()


@pytest.mark.django_db
@pytest.mark.parametrize("view_class", [InlineView, FileView])
def test_a_model_list_read_only_in_an_include_is_serialized_by_its_paths(partial_dir, view_class):
    User.objects.create(username="n33-ada", first_name="Ada", email="ada@example.com")
    client = LiveViewTestClient(view_class)
    client.mount()
    client.render()

    rows = client.rendered_state()["rows"]

    assert [row["username"] for row in rows] == ["n33-ada"]
    assert "email" not in rows[0]


# ---------------------------------------------------------------------------
# N-36: template_paths() and serialize_for_template()
# ---------------------------------------------------------------------------


@dataclass
class Call:
    tool: str
    secret: str = "s3cret"

    @property
    def label(self):
        return "call to %s" % self.tool


@dataclass
class Card:
    title: str
    call: Call
    tags: List[str] = field(default_factory=list)
    password: str = "hunter2"
    notes: str = "not read"

    def get_badge(self):
        return self.title.upper()


class CardsView(LiveView):
    exposure_policy = "explicit"
    template = (
        '<div dj-root dj-view="tests.CardsView">'
        "{% for card in cards %}<h2>{{ card.title }} {{ card.get_badge }}</h2>"
        "<p>{{ card.call.label }}</p>{% for t in card.tags %}{{ t }}{% endfor %}"
        "{{ card.password }}{% endfor %}"
        "{{ featured.title }}{{ whole }}"
        "</div>"
    )


def _cards():
    return [Card("one", Call("search"), ["a", "b"]), Card("two", Call("fetch"))]


def test_template_paths_returns_the_jit_extraction():
    paths = CardsView().template_paths()
    assert sorted(paths["cards"]) == [
        "call.label",
        "get_badge",
        "password",
        "tags",
        "title",
    ]
    assert paths["featured"] == ["title"]
    assert paths["whole"] == []
    assert "*" not in paths


def test_template_paths_is_a_copy():
    view = CardsView()
    view.template_paths()["cards"].append("injected")
    assert "injected" not in view.template_paths()["cards"]


def test_serialize_for_template_takes_only_the_template_paths():
    data = CardsView().serialize_for_template(_cards(), "cards")

    assert data == [
        {
            "title": "one",
            "get_badge": "ONE",
            "call": {"label": "call to search"},
            "tags": ["a", "b"],
        },
        {"title": "two", "get_badge": "TWO", "call": {"label": "call to fetch"}, "tags": []},
    ]


def test_serialize_for_template_keeps_the_serialization_floor():
    data = CardsView().serialize_for_template(_cards(), "cards")
    assert all("password" not in row for row in data)
    assert all("notes" not in row and "secret" not in row["call"] for row in data)


def test_serialize_for_template_single_object_and_plain_values():
    view = CardsView()
    assert view.serialize_for_template(_cards()[0], "featured") == {"title": "one"}
    assert view.serialize_for_template({"title": "x"}, "featured") == {"title": "x"}
    assert view.serialize_for_template("text", "featured") == "text"
    assert view.serialize_for_template(None, "featured") is None


@pytest.mark.django_db
def test_serialize_for_template_models_go_through_the_jit():
    User.objects.create(username="n33-ada", email="ada@example.com")

    class UsersView(LiveView):
        exposure_policy = "explicit"
        template = (
            '<div dj-root dj-view="tests.UsersView">'
            "{% for u in people %}{{ u.username }}{% endfor %}</div>"
        )

    class UserListView(LiveView):
        exposure_policy = "explicit"
        template = (
            '<div dj-root dj-view="tests.UserListView">'
            "{% for u in members %}{{ u.username }}{% endfor %}</div>"
        )

    rows = UsersView().serialize_for_template(
        User.objects.filter(username__startswith="n33-"), "people"
    )
    assert [row["username"] for row in rows] == ["n33-ada"]
    assert "email" not in rows[0]
    as_list = UserListView().serialize_for_template(
        list(User.objects.filter(username__startswith="n33-")), "members"
    )
    assert [row["username"] for row in as_list] == ["n33-ada"]
    assert "email" not in as_list[0]


def test_serialized_cards_render_like_the_objects():
    from djust._rust import render_template

    view = CardsView()
    data = {"cards": view.serialize_for_template(_cards(), "cards")}
    html = render_template(view.template, data)
    assert "one ONE" in html and "call to search" in html and "ab" in html
    assert "hunter2" not in html


class WholeAndFieldView(LiveView):
    exposure_policy = "explicit"
    template = (
        '<div dj-root dj-view="tests.WholeAndFieldView">'
        "{% for card in cards %}{{ card }}|{{ card.title }};{% endfor %}"
        "{{ featured }}|{{ featured.title }}"
        "</div>"
    )


def test_a_plain_object_read_whole_and_by_field_carries_its_text():
    """#3911 for ``serialize_for_template``: an object the template prints whole AND reads a
    field of carries its text beside the field, so ``{{ card }}`` prints it and not a dict.
    ``template_paths()`` keeps that internal: a whole read is still no path there. The loop
    variable ``card`` folds onto ``cards`` and is not a root of its own (#4318)."""
    view = WholeAndFieldView()
    assert view.template_paths() == {"cards": ["title"], "featured": ["title"]}
    rows = view.serialize_for_template(_cards(), "cards")
    assert [row["__str__"] for row in rows] == [str(card) for card in _cards()]
    assert [row["title"] for row in rows] == ["one", "two"]
    one = view.serialize_for_template(_cards()[0], "featured")
    assert one == {"__str__": str(_cards()[0]), "title": "one"}


# ---------------------------------------------------------------------------
# #4277: includes inside component bodies ({% tabs %}, {% split_pane %})
# ---------------------------------------------------------------------------

_PANEL_TABS = (
    "{% load djust_components %}"
    '<div dj-root dj-view="tests.@@">'
    '{% tabs id="t" %}{% tab id="a" label="A" %}{% include "jit_paths/_panel.html" %}{% endtab %}'
    "{% endtabs %}</div>"
)
_PANEL_SPLIT = (
    "{% load djust_components %}"
    '<div dj-root dj-view="tests.@@">'
    '{% split_pane id="s" %}{% include "jit_paths/_panel.html" %}{% pane %}{{ right_name }}'
    "{% endsplit_pane %}</div>"
)


@pytest.fixture
def panel_dir(partial_dir):
    (partial_dir / "jit_paths" / "_panel.html").write_text("{{ panel_name }}{{ panel_rows }}")
    return partial_dir


def _view(template, name):
    return type(
        name, (LiveView,), {"exposure_policy": "explicit", "template": template.replace("@@", name)}
    )


def test_include_inside_tabs_is_inlined_for_template_paths(panel_dir):
    view = _view(_PANEL_TABS, "InTabsView")()
    assert "{{ panel_name }}" in view._get_template_content()
    assert {"panel_name", "panel_rows"} <= set(view.template_paths())


def test_include_inside_split_pane_is_inlined_for_template_paths(panel_dir):
    view = _view(_PANEL_SPLIT, "InSplitView")()
    assert "{{ panel_name }}" in view._get_template_content()
    assert {"panel_name", "panel_rows", "right_name"} <= set(view.template_paths())


def test_names_in_both_split_pane_segments_are_extracted(panel_dir):
    template = (
        "{% load djust_components %}"
        '<div dj-root dj-view="tests.@@">'
        '{% split_pane id="s" %}{{ left_name }}{% pane %}{{ right_name }}{% endsplit_pane %}</div>'
    )
    paths = _view(template, "BothSegmentsView")().template_paths()
    assert {"left_name", "right_name"} <= set(paths)


def test_include_inside_an_opaque_raw_block_is_still_not_inlined(panel_dir):
    from djust._rust import register_raw_block_tag_handler, unregister_raw_block_tag_handler

    class Opaque:
        def render(self, args, body, context):
            return ""

    template = (
        '<div dj-root dj-view="tests.OpaqueView">{% opaque_x %}'
        '{% include "jit_paths/_panel.html" %}{% endopaque_x %}</div>'
    )
    register_raw_block_tag_handler("opaque_x", "endopaque_x", Opaque())
    try:
        content = _view(template, "OpaqueView")()._get_template_content()
    finally:
        unregister_raw_block_tag_handler("opaque_x")
    assert '{% include "jit_paths/_panel.html" %}' in content
    assert "{{ panel_name }}" not in content


class _HeldInTab(LiveView):
    exposure_policy = "explicit"
    template = _PANEL_TABS.replace("@@", "_HeldInTab")

    def mount(self, request, **kwargs):
        self.panel_name = "n"


@pytest.mark.django_db
def test_unsupplied_notice_names_a_held_name_read_in_a_tab_include(panel_dir, settings, caplog):
    import logging

    from djust._internal.exposure import unsupplied as _exposure_unsupplied
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.sessions.backends.db import SessionStore
    from django.test import RequestFactory

    def make_request():
        request = RequestFactory().get("/runtime-explicit/")
        request.user = AnonymousUser()
        request.tenant = None
        request.session = SessionStore()
        request.session.create()
        return request

    settings.DEBUG = True
    _exposure_unsupplied._REPORTED.pop(_HeldInTab, None)
    with caplog.at_level(logging.WARNING, logger="djust.exposure"):
        _HeldInTab().get(make_request())
    messages = [r.getMessage() for r in caplog.records if "_HeldInTab" in r.getMessage()]
    assert any("{{ panel_name }}" in m for m in messages)
