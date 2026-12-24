"""Regression tests for bugs a full review found in the component tags, the admin list and
delete pages, the theme stylesheets and the web-app manifest."""

import datetime
import json
import re
import subprocess
import sys
from urllib.parse import unquote

import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.sessions.models import Session
from django.db.models import F, ProtectedError
from django.template import engines
from django.test import RequestFactory
from django.urls import path

from djust.admin_ext import DjustAdminSite, DjustModelAdmin
from djust.admin_ext.decorators import action, display
from djust.admin_ext.views import ModelDeleteView, ModelListView
from djust.components.components.date_picker import DatePicker
from djust.components.components.wizard import Wizard
from djust.components.data.pagination import PaginationComponent
from djust.components.data.table import TableComponent
from djust.components.layout.tabs import TabsComponent
from djust.components.mixins.base import TypedState


def _dj(source, **context):
    return engines["django"].from_string("{% load djust_components %}" + source).render(context)


def _rust(source, **context):
    from djust.template.backend import DjustTemplateBackend

    backend = DjustTemplateBackend(
        {"NAME": "review_rust", "DIRS": [], "APP_DIRS": False, "OPTIONS": {}}
    )
    return backend.from_string(source).render(context)


both_engines = pytest.mark.parametrize("render", [_dj, _rust])


# ── tags ──


@both_engines
class TestTagArguments:
    def test_a_filter_applies_to_a_variable(self, render):
        html = render(
            "{% modal title=name|upper open=items|length %}body{% endmodal %}",
            name="abc",
            items=[1],
        )
        assert ">ABC</h3>" in html

    def test_a_filter_applies_to_a_quoted_string(self, render):
        html = render('{% card title="q"|upper %}x{% endcard %}')
        assert ">Q</h3>" in html

    def test_a_default_for_a_missing_variable(self, render):
        html = render('{% card title=nope|default:"none" %}x{% endcard %}')
        assert ">none</h3>" in html

    def test_a_quoted_pipe_is_text(self, render):
        assert ">a|b</h3>" in render('{% card title="a|b" %}x{% endcard %}')


@both_engines
class TestTabs:
    SECTIONS = [{"id": 1, "name": "One"}, {"id": 2, "name": "Two"}]

    def test_a_tab_inside_if(self, render):
        source = (
            '{% tabs active="b" %}{% tab id="a" label="A" %}pane a{% endtab %}'
            '{% if staff %}{% tab id="b" label="B" %}pane b{% endtab %}{% endif %}{% endtabs %}'
        )
        html = render(source, staff=True)
        assert html.count('role="tab"') == 2
        assert "pane b" in html and "pane a" not in html
        assert render(source, staff=False).count('role="tab"') == 1

    def test_tabs_from_a_loop_keep_their_own_variables(self, render):
        html = render(
            "{% tabs active=current %}{% for s in sections %}{% tab id=s.id label=s.name %}"
            "pane {{ s.name }} {{ forloop.counter }}{% endtab %}{% endfor %}{% endtabs %}",
            sections=self.SECTIONS,
            current="1",
        )
        assert html.count('role="tab"') == 2
        assert "pane One 1" in html

    def test_an_integer_id_is_selected_by_the_text_a_click_sends(self, render):
        html = render(
            '{% tabs active="2" %}{% tab id=1 label="A" %}pane a{% endtab %}'
            '{% tab id=2 label="B" %}pane b{% endtab %}{% endtabs %}'
        )
        assert "pane b" in html
        assert html.count('aria-selected="true"') == 1

    def test_a_tab_is_escaped_as_the_place_it_stands_in(self, render):
        html = render(
            "{% autoescape off %}{% tabs %}{% autoescape on %}"
            '{% tab id="a" label="A" %}{{ x }}{% endtab %}{% endautoescape %}{% endtabs %}'
            "[{{ x }}]{% endautoescape %}",
            x="<i>",
        )
        assert "&lt;i&gt;" in html and "[<i>]" in html

    def test_the_first_tab_without_an_active_one(self, render):
        html = render(
            "{% tabs %}{% for s in sections %}{% tab id=s.id label=s.name %}pane {{ s.name }}"
            "{% endtab %}{% endfor %}{% endtabs %}",
            sections=self.SECTIONS,
        )
        assert "pane One" in html

    def test_tabs_inside_a_tab(self, render):
        html = render(
            '{% tabs id="o" %}{% if on %}{% tab id="a" label="A" %}{% tabs id="i" %}'
            '{% if on %}{% tab id="x" label="X" %}inner{% endtab %}{% endif %}{% endtabs %}'
            "{% endtab %}{% endif %}{% endtabs %}",
            on=True,
        )
        assert html.count('role="tab"') == 2
        assert "inner" in html


@both_engines
class TestActiveItems:
    def test_an_accordion_with_several_open_items(self, render):
        html = render(
            '{% accordion active=active %}{% accordion_item id="a" title="A" %}x{% endaccordion_item %}'
            '{% accordion_item id="b" title="B" %}x{% endaccordion_item %}'
            '{% accordion_item id="c" title="C" %}x{% endaccordion_item %}{% endaccordion %}',
            active=["a", "c"],
        )
        assert re.findall(r'aria-expanded="(\w+)"', html) == ["true", "false", "true"]

    def test_an_accordion_item_with_an_integer_id(self, render):
        html = render(
            '{% accordion active="1" %}{% accordion_item id=pk title="A" %}x'
            "{% endaccordion_item %}{% endaccordion %}",
            pk=1,
        )
        assert 'aria-expanded="true"' in html

    def test_a_wizard_step_with_an_integer_id(self, render):
        html = render(
            '{% wizard steps=steps active="2" %}x{% endwizard %}',
            steps=[{"id": 1, "label": "A"}, {"id": 2, "label": "B"}],
        )
        assert html.index("dj-wizard__step--completed") < html.index("dj-wizard__step--active")


@both_engines
class TestDatePicker:
    def test_a_range_of_dates(self, render):
        html = render(
            "{% date_picker year=2026 month=3 is_range=True range_start=a range_end=b %}",
            a=datetime.date(2026, 3, 5),
            b=datetime.date(2026, 3, 9),
        )
        assert html.count("dp-day-in-range") == 3

    def test_a_selected_date(self, render):
        html = render(
            "{% date_picker year=2026 month=3 selected=day %}", day=datetime.date(2026, 3, 5)
        )
        assert re.search(r'dp-day-selected"[^>]*dj-value-value="2026-03-05"', html)


# ── component classes ──


def test_component_classes_compare_ids_and_dates():
    wizard = Wizard(steps=[{"id": 1, "label": "A"}, {"id": 2, "label": "B"}], active="2")
    assert "dj-wizard__step--completed" in str(wizard.render())
    picker = DatePicker(year=2026, month=3, selected=datetime.date(2026, 3, 5))
    assert "dp-day-selected" in str(picker.render())
    tabs = TabsComponent(
        tabs=[{"id": 1, "label": "A", "content": "a"}, {"id": 2, "label": "B", "content": "b"}]
    )
    tabs.active = "2"
    assert str(tabs.render()).count("show active") == 1


@pytest.mark.parametrize("counts", [{"total_pages": 0}, {"total_items": 0, "total_pages": 0}])
def test_pagination_of_nothing_is_one_page(counts):
    pagination = PaginationComponent(**counts)
    assert pagination.total_pages == 1
    assert "Page 1 of 1" in str(pagination.render())


@pytest.mark.parametrize(
    "values, expected",
    [
        ([3, None, 1], [None, 1, 3]),
        (["b", None, "a"], [None, "a", "b"]),
        ([2, "x", 10], [10, 2, "x"]),
    ],
)
def test_a_table_sorts_a_column_with_blanks_or_mixed_values(values, expected):
    table = TableComponent(columns=[{"key": "n", "label": "N"}], rows=[{"n": v} for v in values])
    table.sort_column, table.sort_direction = "n", "asc"
    assert [row["n"] for row in table._visible_rows()] == expected
    table.sort_direction = "desc"
    assert [row["n"] for row in table._visible_rows()] == expected[::-1]


def test_a_state_that_extends_another_keeps_the_inherited_fields():
    class Base(TypedState):
        side: str = "right"
        is_open: bool = False

    class Child(Base):
        title: str = "t"

    class Plain(Child):
        pass

    assert dict(Child()) == {"side": "right", "is_open": False, "title": "t"}
    assert dict(Plain(side="left")) == {"side": "left", "is_open": False, "title": "t"}


# ── admin ──


class GroupAdmin(DjustModelAdmin):
    list_display = ["name", "shout", "plain", "long", "by_expression"]
    actions = ["delete_selected", "mark"]

    @display(description="Shout", ordering="name")
    def shout(self, obj):
        return obj.name.upper()

    def plain(self, obj):
        return "p"

    @display(boolean=True)
    def long(self, obj):
        return len(obj.name) > 3

    @display(ordering=F("name"))
    def by_expression(self, obj):
        return obj.name

    @action(description="Mark them")
    def mark(self, request, queryset):
        return None


class SessionAdmin(DjustModelAdmin):
    list_display = ["session_key"]


site = DjustAdminSite(name="review_admin")
site.register(Group, GroupAdmin)
site.register(Session, SessionAdmin)
urlpatterns = [path("review-admin/", site.urls)]


@pytest.fixture
def mounted(db, settings, django_user_model):
    settings.ROOT_URLCONF = __name__
    user = django_user_model.objects.create_superuser("root", password="pw")

    def mount(cls, model, suffix, **kwargs):
        request = RequestFactory().get("/")
        request.user = user
        request.session = {}
        view = cls()
        view._view_registry_id = f"review_admin_{model}_{suffix}"
        view.request = request
        view.mount(request, **kwargs)
        return view

    return mount


@pytest.mark.admin
class TestAdmin:
    def test_a_row_with_a_text_key_can_be_selected(self, mounted):
        Session.objects.create(
            session_key="k1",
            session_data="",
            expire_date=datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc),
        )
        view = mounted(ModelListView, "sessions_session", "list")
        assert "toggle_select" in str(view.render())
        view.toggle_select("k1")
        assert view.get_context_data()["rows"][0]["selected"] is True
        view.toggle_select("k1")
        assert view.selected_ids == []

    def test_a_key_of_the_wrong_type_is_ignored(self, mounted):
        view = mounted(ModelListView, "auth_group", "list")
        view.toggle_select("nope")
        assert view.selected_ids == []

    def test_a_computed_column_sorts_by_its_declared_field(self, mounted):
        for name in ("b", "a", "c"):
            Group.objects.create(name=name)
        view = mounted(ModelListView, "auth_group", "list")
        for column in ("shout", "by_expression"):
            view.sort_by(column)
            assert [g.name for g in view.get_queryset()] == ["a", "b", "c"]
            view.sort_by(column)
            assert [g.name for g in view.get_queryset()] == ["c", "b", "a"]

    def test_a_computed_column_without_a_field_is_not_sortable(self, mounted):
        Group.objects.create(name="a")
        view = mounted(ModelListView, "auth_group", "list")
        columns = {c["name"]: c["sortable"] for c in view.get_context_data()["columns"]}
        assert columns["plain"] is False and columns["name"] is True and columns["shout"] is True
        view.sort_by("plain")
        assert view.ordering is None

    def test_boolean_columns_and_action_names(self, mounted):
        Group.objects.create(name="abcd")
        context = mounted(ModelListView, "auth_group", "list").get_context_data()
        assert context["rows"][0]["values"][3] == "Yes"
        assert [a["label"] for a in context["actions"]] == ["Delete selected items", "Mark them"]

    def test_a_field_named_like_an_admin_attribute_shows_its_value(self):
        # ``Permission.content_type`` stands in: give the base class an attribute of that name.
        admin = DjustModelAdmin(Permission, site)
        permission = Permission(name="n", codename="c")
        assert admin.get_field_value(permission, "codename") == "c"
        DjustModelAdmin.codename = lambda self, obj: "wrong"
        try:
            assert admin.get_field_value(permission, "codename") == "c"
        finally:
            del DjustModelAdmin.codename

    def test_a_protected_row_explains_why_it_stays(self, mounted, monkeypatch):
        group = Group.objects.create(name="kept")

        def refuse(self, *args, **kwargs):
            raise ProtectedError("no", {Permission(pk=1, name="secret name")})

        monkeypatch.setattr(Group, "delete", refuse)
        view = mounted(ModelDeleteView, "auth_group", "delete", object_id=str(group.pk))
        view.confirm_delete()
        html = str(view.render())
        assert "permissions" in view.delete_error and view.delete_error in html
        assert "secret name" not in html
        assert view.is_deleting is False and not view.redirect_url

        monkeypatch.setattr(GroupAdmin, "delete_selected", refuse)
        view = mounted(ModelListView, "auth_group", "list")
        view.toggle_select(group.pk)
        view.run_action("delete_selected")
        assert view.action_error in str(view.render())
        assert view.selected_ids == [group.pk]


def test_an_exception_whose_text_fails_is_still_reported():
    from djust.security.error_handling import handle_exception

    class Broken(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    assert handle_exception(Broken(), error_type="event")


# ── theming and the manifest ──


def test_the_stylesheet_is_sent_again_when_its_content_changes(rf, monkeypatch):
    from djust.theming import views

    for view, generator in (
        (views.theme_css_view, "generate_css_for_state"),
        (views.deferred_theme_css_view, "generate_deferred_css_for_state"),
    ):
        monkeypatch.setattr(views, generator, lambda state, css_prefix="": "a{}")
        request = rf.get("/")
        request.session = {}
        etag = view(request)["ETag"]
        request = rf.get("/", headers={"If-None-Match": etag})
        request.session = {}
        assert view(request).status_code == 304
        monkeypatch.setattr(views, generator, lambda state, css_prefix="": "b{}")
        request = rf.get("/", headers={"If-None-Match": etag})
        request.session = {}
        response = view(request)
        assert response.status_code == 200 and response.content == b"b{}"


def test_the_stylesheet_url_is_the_same_in_every_process():
    code = (
        "import django; from django.conf import settings;"
        "settings.configure(ROOT_URLCONF='djust.theming.urls', INSTALLED_APPS=[]); django.setup();"
        "from django.test import RequestFactory; from djust.theming.api import get_theme_css_url;"
        "r = RequestFactory().get('/'); r.session = {}; print(get_theme_css_url(r))"
    )
    urls = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={"PYTHONPATH": ":".join(sys.path), "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    }
    assert len(urls) == 1 and "?v=" in urls.pop()


def test_toggling_without_a_dark_mode_stays_light(rf):
    from djust.theming.manager import ThemeManager

    request = rf.get("/")
    request.session = {}
    manager = ThemeManager(request)
    manager.config = {**manager.config, "enable_dark_mode": False}
    assert manager.toggle_mode() == "light"
    assert manager.get_state().resolved_mode == "light"


def test_the_manifest_survives_its_data_uri():
    from djust.templatetags.djust_pwa import djust_pwa_manifest

    href = re.search(r'href="([^"]+)"', str(djust_pwa_manifest(name="A & B")))[1]
    assert "#" not in href
    manifest = json.loads(unquote(href.split(",", 1)[1]))
    assert manifest["background_color"] == "#ffffff" and manifest["name"] == "A & B"


def test_render_labels_hides_the_label():
    from django import forms

    from djust.frameworks import get_adapter

    field = forms.CharField(label="Town")
    adapter = get_adapter("bootstrap5")
    assert "Town" in adapter.render_field(field, "town", "", [])
    assert "Town" not in adapter.render_field(field, "town", "", [], render_labels=False)
    assert "Town" in adapter.render_field(
        field, "town", "", [], render_labels=False, render_label=True
    )


# ── theme packs and form tags ──


class TestThemePacks:
    def _state(self, pack):
        from djust.theming.manager import ThemeState

        return ThemeState(
            theme="material", preset="default", mode="light", resolved_mode="light", pack=pack
        )

    def test_the_deferred_stylesheet_carries_the_pack_styles(self):
        from djust.theming.manager import generate_deferred_css_for_state

        css = generate_deferred_css_for_state(self._state("corporate"))
        for part in ("Icon Styles", "Animation Styles", "Pattern Styles", "Interaction Styles"):
            assert part in css

    def test_every_pack_writes_valid_translucent_colours_and_spares_charts(self):
        from djust.theming.pack_css_generator import ThemePackCSSGenerator
        from djust.theming.theme_packs import THEME_PACKS

        for name in THEME_PACKS:
            css = ThemePackCSSGenerator(pack_name=name).generate_pack_additions()
            assert "hsla(var(" not in css, name
            assert not re.search(r"(?m)^svg[ {]", css), name


@both_engines
class TestThemeFormTags:
    def test_a_radio_option_is_checked_across_types(self, render):
        for selected, value in ((2, "2"), ("2", 2)):
            html = render(
                '{% load theme_components %}{% theme_radio "size" options=options selected=selected %}',
                options=[{"value": 1, "label": "S"}, {"value": value, "label": "M"}],
                selected=selected,
            )
            assert html.count("checked") == 1
            assert re.search(r'value="2"[^>]*checked', html)

    def test_attributes_reach_the_control(self, render):
        html = render(
            '{% load theme_components %}{% theme_checkbox "agree" id="agree-7" label="I agree" '
            'dj_change="toggle" checked=True %}'
        )
        assert re.search(r'<input[^>]*id="agree-7"[^>]*dj-change="toggle"', html)
        assert 'for="agree-7"' in html
        assert html.count("checked") == 1
        html = render('{% load theme_components %}{% theme_textarea "bio" dj_input="typed" %}')
        assert re.search(r'<textarea[^>]*dj-input="typed"', html)
        html = render(
            '{% load theme_components %}{% theme_radio "s" options=options dj_change="pick" %}',
            options=[{"value": "1", "label": "S"}],
        )
        assert re.search(r'<input[^>]*dj-change="pick"', html)

    def test_fractional_progress(self, render):
        html = render("{% load theme_components %}{% theme_progress value=0.5 max=1 %}")
        assert "progress-w-50" in html
        assert "progress-w-34" in render(
            "{% load theme_components %}{% theme_progress value=v %}", v="33.5"
        )

    def test_a_brace_in_the_page_url(self, render):
        html = render(
            "{% load theme_components %}{% theme_pagination current_page=1 total_pages=2 url_pattern=u %}",
            u="?q={x}&page={}",
        )
        assert "{x}" in html and "page=2" in html


# ── the raw-body tags on the Rust engine ──


def test_a_tag_inside_tabs_sees_the_request_and_reports_its_own_error(rf):
    from django import template
    from django.template import Context

    from djust.template.backend import DjustTemplateBackend

    library = template.Library()

    class Who(template.Node):
        def render(self, context: Context) -> str:
            return context.request.path

    class Boom(template.Node):
        def render(self, context: Context) -> str:
            raise ValueError("the real cause")

    library.tag("who", lambda parser, token: Who())
    library.tag("boom", lambda parser, token: Boom())
    module = type(sys)("review_tags_module")
    module.register = library
    sys.modules["review_tags_module"] = module
    try:
        backend = DjustTemplateBackend(
            {
                "NAME": "review_raw",
                "DIRS": [],
                "APP_DIRS": False,
                "OPTIONS": {"debug": True, "libraries": {"review_tags": "review_tags_module"}},
            }
        )
        source = '{%% load review_tags %%}{%% tabs %%}{%% tab id="a" label="A" %%}{%% %s %%}{%% endtab %%}{%% endtabs %%}'
        request = rf.get("/here/")
        assert "/here/" in backend.from_string(source % "who").render({}, request)
        with pytest.raises(ValueError, match="the real cause"):
            backend.from_string(source % "boom").render({}, request)
    finally:
        del sys.modules["review_tags_module"]


# ── checks and generators ──


def _template_findings(tmp_path, settings, source):
    from djust.checks.templates import check_templates

    (tmp_path / "page.html").write_text(source)
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [str(tmp_path)],
            "APP_DIRS": False,
            "OPTIONS": {},
        }
    ]
    return {
        message.id for message in check_templates(None) if str(tmp_path) in str(message.file_path)
    }


def test_checks_skip_verbatim_text_and_alpine(tmp_path, settings):
    markup = (
        '<div dj-view=""><p dj-root><button @click="go">x</button></p></div>'
        "<script>document.addEventListener('djust:push_event', f)</script>"
    )
    wanted = {"djust.T001", "djust.T004", "djust.T005", "djust.T013"}
    assert wanted <= _template_findings(tmp_path, settings, markup)
    shown = "{% verbatim %}" + markup + "{% endverbatim %}"
    assert not wanted & _template_findings(tmp_path, settings, shown)
    alpine = '<div x-data="{}"><button @click="go">x</button></div>'
    assert "djust.T001" not in _template_findings(tmp_path, settings, alpine)
