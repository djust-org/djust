"""Ready-made list, detail and form views (``djust.generic``).

The list's state is its URL: each test drives it as a page GET, a ``url_change`` or an event
and reads the rendered page. Records out of a person's queryset must not appear anywhere on it,
the filter options included.
"""

import json
import re
from html import unescape
from urllib.parse import parse_qs

import pytest
from asgiref.sync import sync_to_async
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection, models
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path

from djust.decorators import event_handler
from djust.generic import (
    LiveCreateView,
    LiveDetailView,
    LiveFormView,
    LiveListView,
    LiveUpdateView,
)
from djust.testing import LiveViewTestClient


class GenericProject(models.Model):
    name = models.CharField(max_length=100)
    status = models.CharField(
        max_length=10, choices=[("open", "Open now"), ("done", "Finished")], default="open"
    )
    urgent = models.BooleanField(default=False)
    due = models.DateField(null=True, blank=True)
    api_token = models.CharField(max_length=40, blank=True)
    owner = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "demo_app"
        db_table = "djust_generic_test_project"
        verbose_name = "project"

    def __str__(self):
        return self.name

    def shout(self):
        return self.name.upper()


class ProjectList(LiveListView):
    model = GenericProject
    list_display = ["name", "status", "urgent", "owner"]
    search_fields = ["name", "owner__username"]
    filter_fields = ["status", "urgent", "owner"]
    paginate_by = 3
    object_url = "generic-detail"
    create_url = "generic-create"

    def get_queryset(self):
        return super().get_queryset().exclude(name__startswith="hidden")


class ProjectDetail(LiveDetailView):
    model = GenericProject
    display_fields = ["name", "status", "shout"]
    edit_url = "generic-edit"
    list_url = "generic-list"

    def get_queryset(self):
        return super().get_queryset().exclude(name__startswith="hidden")

    @event_handler
    def remove(self):
        self.object.delete()
        self.live_redirect("/projects/")


class ProjectCreate(LiveCreateView):
    model = GenericProject
    fields = ["name", "status"]
    success_url = "generic-list"


class ProjectEdit(LiveUpdateView):
    model = GenericProject
    fields = ["name", "status"]
    success_url = "generic-list"

    def get_queryset(self):
        return super().get_queryset().exclude(name__startswith="hidden")


urlpatterns = [
    path("projects/", ProjectList.as_view(), name="generic-list"),
    path("projects/new/", ProjectCreate.as_view(), name="generic-create"),
    path("projects/<int:pk>/", ProjectDetail.as_view(), name="generic-detail"),
    path("projects/<int:pk>/edit/", ProjectEdit.as_view(), name="generic-edit"),
]


@pytest.fixture(autouse=True)
def _pages(db):
    if GenericProject._meta.db_table not in connection.introspection.table_names():
        with connection.schema_editor() as editor:
            editor.create_model(GenericProject)
    with override_settings(ROOT_URLCONF=__name__):
        yield


@pytest.fixture
def projects():
    users = get_user_model().objects
    ada = users.create_user(username="ada")
    secret = users.create_user(username="secret-owner")
    make = GenericProject.objects.create
    made = [
        make(name="api", owner=ada, urgent=True),
        make(name="billing", status="done", owner=ada),
        make(name="cart"),
        make(name="docs", status="done"),
        make(name="email <b>", urgent=True),
    ]
    make(name="hidden plan", owner=secret)
    return made


def _client(view, query="", **kwargs):
    client = LiveViewTestClient(view)
    client.mount(query_params=query, **kwargs)
    return client


def _names(html):
    """The first cell of each row."""
    body = html.split("<tbody", 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r"<tr[^>]*>\s*<td[^>]*>(.*?)</td>", body, re.S)
    return [unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in cells]


def _list(query="", view=ProjectList):
    return _client(view, query).render()


def _navigation(client):
    return client.view_instance._pending_navigation


# -- the list, from its URL ------------------------------------------------------------


def test_page_get_shows_the_first_page(projects):
    response = Client().get("/projects/")
    html = response.content.decode()
    assert response.status_code == 200
    assert html.count("<main") == 1 and "<title>Projects</title>" in html
    assert _names(html) == ["api", "billing", "cart"]
    assert 'href="/projects/%s/"' % projects[0].pk in html
    assert 'href="/projects/new/"' in html
    assert "Open now" in html and "ada" in html and "Yes" in html


@pytest.mark.parametrize(
    "query, expected",
    [
        ("page=2", ["docs", "email <b>"]),
        ("page=99", ["docs", "email <b>"]),
        ("q=BILL", ["billing"]),
        ("q=ada", ["api", "billing"]),
        ("q=ada+api", ["api"]),
        ("status=done", ["billing", "docs"]),
        ("urgent=true", ["api", "email <b>"]),
        ("urgent=false&status=open", ["cart"]),
        ("sort=-name", ["email <b>", "docs", "cart"]),
        ("sort=-name&status=done", ["docs", "billing"]),
        ("q=nothing", []),
        ("status=&q=&page=&sort=", ["api", "billing", "cart"]),
    ],
)
def test_url_selects_the_rows(projects, query, expected):
    assert _names(_list(query)) == expected


def test_a_relation_filters_by_pk_and_offers_only_visible_owners(projects):
    html = _list("owner=%s" % projects[0].owner_id)
    assert _names(html) == ["api", "billing"]
    assert "ada</option>" in html
    assert "secret-owner" not in html
    # An owner the list does not offer is an invalid value, not an empty or widened list.
    hidden = GenericProject.objects.get(name="hidden plan").owner_id
    html = _list("owner=%s" % hidden)
    assert 'role="alert"' in html and "hidden plan" not in html


@pytest.mark.parametrize(
    "query",
    [
        "page=abc",
        "page=0",
        "page=-1",
        "sort=owner__password",
        "sort=api_token",
        "status=bogus",
        "urgent=maybe",
        "owner=x",
        "q=" + "x" * 201,
        "q=%00",
        "page=1&page=abc",
    ],
)
def test_an_invalid_value_is_reported_and_the_rest_of_the_url_kept(projects, query):
    kept = "&urgent=true" if not query.startswith("urgent") else "&status=open"
    response = Client().get("/projects/?" + query + kept)
    html = response.content.decode()
    assert response.status_code == 200
    assert 'role="alert"' in html
    names = _names(html)
    assert names == (
        ["api", "email <b>"] if "urgent=true" in kept else ["api", "cart", "email <b>"]
    )


def test_values_are_escaped(projects):
    html = _list("q=" + "%22%3E%3Cimg%20src%3E")
    assert "<img" not in html and "&lt;img src&gt;" in html
    assert "email &lt;b&gt;" in _list("page=2")


def test_links_keep_the_rest_of_the_url(projects):
    html = _list("status=open&utm=mail&page=1&sort=name")
    links = [unescape(href) for href in re.findall(r'<a href="(\?[^"]*)"[^>]*dj-patch', html)]
    parsed = [parse_qs(link[1:]) for link in links]
    assert {"status": ["open"], "utm": ["mail"], "sort": ["-name"], "page": ["1"]} in parsed
    assert all(p["status"] == ["open"] and p["utm"] == ["mail"] for p in parsed)
    assert 'aria-sort="ascending"' in html


def test_url_change_moves_the_list_without_a_remount(projects):
    client = _client(ProjectList, "page=2")
    client.url_change("sort=-name")
    assert _names(client.render()) == ["email <b>", "docs", "cart"]
    client.url_change("page=2")
    assert _names(client.render()) == ["docs", "email <b>"]


def test_search_event_patches_the_url_and_starts_at_page_one(projects):
    client = _client(ProjectList, "page=2&status=done&utm=mail")
    client.send_event("set_search", value="bill")
    assert _names(client.render()) == ["billing"]
    (nav,) = _navigation(client)
    assert nav["type"] == "live_patch" and nav["replace"] is True
    assert nav["params"] == {"q": "bill", "status": "done", "utm": "mail"}
    client.send_event("set_search", value="")
    assert _navigation(client)[-1]["params"] == {"status": "done", "utm": "mail"}


def test_the_search_box_is_replaced_only_when_the_url_changes_the_search(projects):
    """The browser keeps a focused box's text, so Back must bring a new box, typing must not."""
    client = _client(ProjectList)

    def box():
        return re.search(r'dj-key="(search-\d+)"', client.render()).group(1)

    first = box()
    client.send_event("set_search", value="bill")
    client.url_change("q=bill&status=done")
    assert box() == first
    client.url_change("")
    assert box() != first


def test_submitted_filters_accept_only_declared_names(projects):
    client = _client(ProjectList, "sort=-name")
    client.send_event("apply_filters", q="", status="done", sort="name", page="9", evil="1")
    (nav,) = _navigation(client)
    assert nav["params"] == {"status": "done", "sort": "-name"}
    assert _names(client.render()) == ["docs", "billing"]


def test_rows_with_equal_sort_values_never_repeat_across_pages(projects):
    seen = _names(_list("sort=status")) + _names(_list("sort=status&page=2"))
    assert sorted(seen) == ["api", "billing", "cart", "docs", "email <b>"]


def test_every_render_reads_the_current_rows(projects):
    client = _client(ProjectList)
    client.render()
    projects[0].delete()
    assert _names(client.render()) == ["billing", "cart", "docs"]


def test_query_count_does_not_grow_with_the_rows(projects):
    client = _client(ProjectList)
    client.render()
    with CaptureQueriesContext(connection) as few:
        client.render()
    ada = projects[0].owner
    for number in range(20):
        GenericProject.objects.create(name="a%s" % number, owner=ada)
    client.view_instance.paginate_by = 50
    with CaptureQueriesContext(connection) as many:
        client.render()
    assert len(many) <= len(few)
    rows = [q for q in many if "ORDER BY" in q["sql"] and "api_token" in q["sql"]]
    assert len(rows) == 1, [q["sql"] for q in many]


# -- the list, with a template and filters of its own ----------------------------------


class RangeForm(forms.Form):
    due__gte = forms.DateField(required=False, label="Due from")
    status__in = forms.MultipleChoiceField(
        choices=GenericProject._meta.get_field("status").choices, required=False
    )


class CustomList(LiveListView):
    template_name = None
    template = (
        "<div dj-root>{% for p in projects %}[{{ p.name }}]{% endfor %}"
        "{{ page_obj.count }}/{{ is_paginated }}/{{ ui.rows|length }}</div>"
    )
    queryset = GenericProject.objects.all()
    context_object_name = "projects"
    filter_form_class = RangeForm
    sort_fields = ["name"]
    ordering = "-name"


def test_a_template_of_your_own_reads_the_rows(projects):
    html = _list("status__in=done", CustomList)
    assert "[docs][billing]2/False/0" in html


def test_a_filter_form_field_is_a_lookup(projects):
    projects[2].due = "2026-05-01"
    projects[2].save()
    assert "[cart]1/" in _list("due__gte=2026-04-01", CustomList)
    assert "]0/" not in _list("due__gte=junk", CustomList)


def test_a_repeated_filter_value_survives_an_event(projects):
    client = _client(CustomList, "status__in=done&status__in=open")
    client.send_event("apply_filters", status__in=["done", "open"], due__gte="")
    (nav,) = _navigation(client)
    assert nav["path"].endswith("?status__in=done&status__in=open")
    assert "/6/" not in client.render() and "]6/" in client.render()


def test_each_search_word_past_a_to_many_relation_costs_one_subquery(projects):
    """Joining once per word multiplied the rows: eight words took seconds, seventy failed."""
    ada = projects[0].owner
    for number in range(8):
        ada.groups.add(Group.objects.create(name="team a%d" % number))

    class Users(LiveListView):
        model = get_user_model()
        list_display = ["username"]
        search_fields = ["groups__name"]

    view = _client(Users).view_instance
    everyone = get_user_model().objects.all()
    found = view.search_queryset(everyone, "team a1 a2 a3 a4 a5 a6 a7")
    assert [user.username for user in found] == ["ada"]
    assert not view.search_queryset(everyone, "team nowhere")
    # Repeated words count once, and the number used is bounded.
    many = " ".join("a%d" % number for number in range(70))
    assert str(view.search_queryset(everyone, many).query).count("SELECT") == 11
    assert str(view.search_queryset(everyone, "a " * 70).query).count("SELECT") == 2


class SecretFilter(forms.Form):
    owner__password__startswith = forms.CharField(required=False)


def test_a_filter_form_cannot_filter_on_a_sensitive_field(projects):
    class Leaky(ProjectList):
        filter_form_class = SecretFilter

    with pytest.raises(ImproperlyConfigured, match="owner__password__startswith"):
        _list("owner__password__startswith=pbkdf2", view=Leaky)


def test_a_relation_ordered_by_a_sensitive_field_is_not_sortable(projects, monkeypatch):
    client = _client(ProjectList)
    assert "owner" in client.view_instance._sortable(GenericProject)
    monkeypatch.setattr(get_user_model()._meta, "ordering", ["-password"])
    assert "owner" not in client.view_instance._sortable(GenericProject)

    class Explicit(ProjectList):
        sort_fields = ["owner"]

    with pytest.raises(ImproperlyConfigured, match="ordered by a sensitive field"):
        _list(view=Explicit)
    monkeypatch.setattr(get_user_model()._meta, "ordering", ["date_joined__year"])
    assert "owner" in client.view_instance._sortable(GenericProject)


class OwnerFilter(forms.Form):
    owner__in = forms.ModelMultipleChoiceField(
        queryset=get_user_model()._default_manager.all(), required=False
    )


def test_a_lookup_name_is_not_taken_for_a_field(projects, monkeypatch):
    monkeypatch.setattr(get_user_model(), "djust_serializable_fields", ["username"], raising=False)

    class ByOwner(ProjectList):
        filter_fields = []
        filter_form_class = OwnerFilter

    assert _names(_list("owner__in=%d" % projects[0].owner.pk, view=ByOwner)) == ["api", "billing"]


def test_search_leaves_the_choice_of_database_to_the_router(projects):
    """Pinning the inner query failed when a router picked another replica for the outer one."""

    class Users(LiveListView):
        model = get_user_model()
        search_fields = ["groups__name"]

    view = _client(Users).view_instance
    found = view.search_queryset(get_user_model().objects.all(), "a")
    assert found.query.where.children[0].rhs._db is None


def test_a_column_may_name_the_stored_id_of_a_relation(projects):
    class Ids(ProjectList):
        list_display = ["owner_id", "name"]

    assert _names(_list(view=Ids))[0] == str(projects[0].owner_id)


@pytest.mark.parametrize("uri", ["http://[", 7, None])
def test_an_unreadable_uri_does_not_break_the_page(projects, uri):
    view = _client(ProjectList).view_instance
    view.handle_params({"status": "done"}, uri)
    assert view.get_context_data()["ui"]["clear_url"] == "?"


def test_text_no_url_can_carry_is_not_kept(projects):
    client = _client(ProjectList)
    client.send_event("set_search", value="\ud800")
    assert len(_names(client.render())) == 3


class NoPages(LiveListView):
    model = GenericProject
    paginate_by = None


def test_a_bare_list_shows_every_row_by_its_name(projects):
    html = _list(view=NoPages)
    assert len(_names(html)) == 6
    assert "dj-generic-pages" not in html and "<form" not in html


@pytest.mark.parametrize(
    "options, message",
    [
        ({"list_display": ["name", "api_token"]}, "sensitive"),
        ({"list_display": ["owner__password"]}, "sensitive"),
        ({"search_fields": ["owner__password"]}, "sensitive"),
        ({"sort_fields": ["api_token"]}, "sensitive"),
        ({"filter_fields": ["name"]}, "no choices"),
        ({"list_display": ["nope"]}, "no field or attribute"),
        ({"search_fields": ["shout"]}, "not a database field"),
        ({"filter_fields": ["status"], "page_param": "status"}, "own parameter"),
        ({"model": None}, "missing a QuerySet"),
    ],
)
def test_a_wrong_declaration_says_what_is_wrong(projects, options, message, settings):
    settings.DJUST_SENSITIVE_FIELDS = ["api_token"]
    view = type("Wrong", (LiveListView,), {"model": GenericProject, **options})
    client = _client(view, "q=a")
    with pytest.raises(ImproperlyConfigured, match=message):
        client.view_instance.get_context_data()


def test_configuration_refused_when_the_class_is_defined():
    with pytest.raises(ImproperlyConfigured, match="must be a list"):
        type("Text", (LiveListView,), {"search_fields": "name"})
    with pytest.raises(ImproperlyConfigured, match="filter_form_class"):
        type("Params", (LiveListView,), {"params_form": RangeForm})


# -- detail ----------------------------------------------------------------------------


def test_detail_shows_the_record_and_its_links(projects):
    html = Client().get("/projects/%s/" % projects[1].pk).content.decode()
    assert "<h1>billing</h1>" in html
    assert "Finished" in html and "BILLING" in html
    assert 'href="/projects/%s/edit/"' % projects[1].pk in html


def test_a_missing_and_an_unreachable_record_are_the_same_denial(projects):
    hidden = GenericProject.objects.get(name="hidden plan")
    for page in ("/projects/%s/", "/projects/%s/edit/"):
        missing, unreachable = (Client().get(page % pk) for pk in (10**6, hidden.pk))
        assert missing.status_code == unreachable.status_code == 403
        assert "hidden plan" not in unreachable.content.decode()


def test_detail_event_uses_the_current_record(projects):
    pk = projects[0].pk
    client = _client(ProjectDetail, route_kwargs={"pk": pk})
    client.send_event("remove")
    assert not GenericProject.objects.filter(pk=pk).exists()
    assert _navigation(client)[-1]["path"] == "/projects/"
    client.render()  # the frame of that same event


# -- forms -----------------------------------------------------------------------------


def test_create_saves_once_and_goes_to_the_list(projects):
    client = _client(ProjectCreate)
    html = client.render()
    assert "<h1>New project</h1>" in html and 'name="name"' in html
    client.send_event("submit_form", name="", status="open")
    assert GenericProject.objects.count() == 6
    assert client.view_instance.field_errors["name"]
    client.send_event("submit_form", name="new one", status="done", api_token="injected")
    made = GenericProject.objects.get(name="new one")
    assert (made.status, made.api_token) == ("done", "")
    assert client.view_instance.object == made
    assert _navigation(client)[-1]["path"] == "/projects/"


def test_create_without_a_destination_stays_and_clears_the_form(projects):
    view = type("Stay", (ProjectCreate,), {"success_url": None, "__module__": __name__})
    client = _client(view)
    client.send_event("submit_form", name="stayed", status="open")
    assert client.view_instance.form_data["name"] == ""
    assert "Saved." in client.render() and not _navigation(client)


def test_update_edits_only_its_record(projects):
    client = _client(ProjectEdit, route_kwargs={"pk": projects[0].pk})
    assert 'value="api"' in client.render()
    client.send_event("submit_form", name="api 2", status="done")
    projects[0].refresh_from_db()
    assert (projects[0].name, projects[0].status) == ("api 2", "done")
    assert GenericProject.objects.count() == 6
    assert _navigation(client)[-1]["path"] == "/projects/"


class GroupForm(forms.ModelForm):
    permissions = forms.ModelMultipleChoiceField(
        Permission.objects.filter(codename__in=["add_group", "change_group"]), required=False
    )

    class Meta:
        model = Group
        fields = ["name", "permissions"]


class GroupEdit(LiveUpdateView):
    model = Group
    form_class = GroupForm

    def form_valid(self, form):
        if form.cleaned_data["name"] != "unsaved":
            form.save()


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["renamed", "unsaved"])
def test_a_many_to_many_field_keeps_its_selection_after_a_save(name):
    group = Group.objects.create(name="staff")
    pks = sorted(GroupForm.base_fields["permissions"].queryset.values_list("pk", flat=True))
    group.permissions.set(pks)
    client = _client(GroupEdit, route_kwargs={"pk": group.pk})
    client.send_event("submit_form", name=name, permissions=[str(pk) for pk in pks])
    assert sorted(client.view_instance.form_data["permissions"]) == pks
    assert client.render().count("selected") == len(pks) == 2
    # Saved again without the field: what the page holds is still a valid selection.
    client.send_event("submit_form", name="again")
    group.refresh_from_db()
    assert group.name == "again"
    assert sorted(group.permissions.values_list("pk", flat=True)) == pks


class PickForm(forms.Form):
    permissions = GroupForm.base_fields["permissions"]


class Pick(LiveFormView):
    form_class = PickForm

    def form_valid(self, form):
        pass


@pytest.mark.django_db
def test_a_plain_form_holds_the_keys_of_a_multiple_model_choice():
    pk = GroupForm.base_fields["permissions"].queryset.first().pk
    client = _client(Pick)
    client.send_event("submit_form", permissions=[str(pk)])
    assert client.view_instance.form_data["permissions"] == [pk]


def test_update_is_refused_once_the_record_leaves_the_queryset(projects):
    client = _client(ProjectEdit, route_kwargs={"pk": projects[0].pk})
    GenericProject.objects.filter(pk=projects[0].pk).update(name="hidden now")
    try:
        client.send_event("submit_form", name="stolen", status="done")
    except PermissionDenied:
        pass
    projects[0].refresh_from_db()
    assert projects[0].name == "hidden now"


def test_model_form_views_need_their_fields_named():
    view = type("NoFields", (LiveCreateView,), {"model": GenericProject})
    with pytest.raises(ImproperlyConfigured, match="form_class, or model and fields"):
        _client(view)


class ContactForm(forms.Form):
    email = forms.EmailField()


class Contact(LiveFormView):
    title = "Contact"
    form_class = ContactForm
    saved_message = "Thanks."
    received: list = []

    def form_valid(self, form):
        self.received.append(form.cleaned_data["email"])
        super().form_valid(form)


def test_a_plain_form_does_what_form_valid_says():
    client = _client(Contact)
    client.send_event("submit_form", email="nope")
    client.send_event("submit_form", email="a@example.com")
    assert Contact.received == ["a@example.com"]
    assert "Thanks." in client.render()


# -- the transports --------------------------------------------------------------------


def test_http_fallback_event_answers_with_the_searched_list(projects):
    browser = Client()
    browser.get("/projects/?status=done")
    answer = browser.post(
        "/projects/?status=done",
        data=json.dumps({"event": "set_search", "params": {"value": "doc"}}),
        content_type="application/json",
    )
    assert answer.status_code == 200, answer.content
    body = answer.content.decode()
    assert "live_patch" in body and "doc" in body
    # The next event arrives from the patched URL.
    answer = browser.post(
        "/projects/?status=done&q=doc",
        data=json.dumps({"event": "set_search", "params": {"value": ""}}),
        content_type="application/json",
    )
    assert answer.status_code == 200 and "billing" in answer.content.decode()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_socket_mount_event_and_url_change(settings):
    from channels.testing import WebsocketCommunicator
    from django.contrib.sessions.backends.db import SessionStore

    from djust.tests._ws_frames import receive_until
    from djust.websocket import LiveViewConsumer

    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    for name in ("alpha", "beta", "gamma", "delta"):
        await sync_to_async(GenericProject.objects.create)(name=name)
    session = SessionStore()
    await sync_to_async(session.create)()
    socket = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/live/")
    socket.scope["session"] = session
    assert (await socket.connect())[0]

    async def turn(frame, wanted):
        await socket.send_json_to(frame)
        frames = await receive_until(
            socket, lambda got: any(f.get("type") in wanted for f in got), what=str(wanted)
        )
        return json.dumps(frames)

    mounted = await turn(
        {
            "type": "mount",
            "view": __name__ + ".ProjectList",
            "url": "/projects/",
            "params": {"sort": "-name"},
        },
        {"mount", "error"},
    )
    assert "gamma" in mounted and "alpha" not in mounted
    drawn = {"render", "error"}
    found = await turn({"type": "event", "event": "set_search", "params": {"value": "alp"}}, drawn)
    assert "alpha" in found and '"error"' not in found
    back = await turn({"type": "url_change", "params": {}, "uri": "/projects/"}, drawn)
    assert "beta" in back and '"error"' not in back
    await socket.disconnect()
