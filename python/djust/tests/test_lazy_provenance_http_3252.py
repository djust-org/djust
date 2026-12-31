"""#3252 authored byte provenance, HTML5 survival and isolated HTTP events."""

import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory, override_settings
from django.urls import path as url_path

from djust import LiveView
from djust._rust import RustLiveView, authored_lazy_elements
from djust.decorators import event_handler, state
from djust.tenants.mixin import TenantMixin
from djust.tenants.resolvers import TenantInfo
from djust.tests._frames import legacy_type

MOD = __name__
TAG = '<div dj-view="' + MOD + '.Child" dj-lazy></div>'


def test_moduleless_parent_registers_without_crashing():
    from djust._internal.state.lazy_containers import register_lazy_containers
    from djust._internal.render.render_provenance import RenderedHTML

    # Match #2488's names-only eval namespace: type() cannot copy __name__.
    cls = eval('type("Moduleless", (), {"exposure_policy": "explicit"})', {})  # noqa: S307
    assert not hasattr(cls, "__module__")
    parent = cls()
    html, spans, _ = render(TAG)
    registered = register_lazy_containers(
        parent, request("get", {}), RenderedHTML(html, tuple(spans))
    )
    assert len(parent._http_lazy_containers) == 1
    assert 'data-djust-lazy-id="lazy_' in registered


class Child(LiveView):
    exposure_policy = "explicit"
    template = '<div><span class="count">{{ count }}</span><button dj-click="inc">+</button></div>'
    mounts = 0
    # An explicit lazy child keeps exactly its persist="server" fields between POSTs.
    count = state(0, persist="server")

    def mount(self, request, **kwargs):
        type(self).mounts += 1

    @event_handler()
    def inc(self, **kwargs):
        self.count += 1


class Page(LiveView):
    exposure_policy = "explicit"
    template = (
        '<div dj-root><section id="one">'
        + TAG
        + '</section><section id="two">'
        + TAG
        + "</section></div>"
    )
    extra = state("é")


urlpatterns = [url_path("lazy/", Page.as_view())]


@pytest.fixture(autouse=True)
def _allowed_modules():
    with override_settings(LIVEVIEW_ALLOWED_MODULES=["djust", MOD], DEBUG=False):
        yield


@pytest.mark.django_db
def test_real_http_middleware_session_keeps_stable_addresses(settings):
    from django.test import Client

    settings.ROOT_URLCONF = __name__
    client = Client(enforce_csrf_checks=True)
    response = client.get("/lazy/")
    ids = re.findall(r'data-djust-lazy-id="([^"]+)"', response.content.decode())
    assert len(ids) == 2
    for view_id, expected in [(ids[0], 1), (ids[1], 1), (ids[0], 2), (ids[1], 2)]:
        response = client.post(
            "/lazy/",
            json.dumps({"view_id": view_id}),
            content_type="application/json",
            HTTP_X_DJUST_EVENT="inc",
            HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
        )
        assert response.status_code == 200, response.content
        assert re.search(
            r'class="count"[^>]*>' + str(expected) + "</span>", json.loads(response.content)["html"]
        )
    assert re.findall(r'data-djust-lazy-id="([^"]+)"', client.get("/lazy/").content.decode()) == ids
    other = Client(enforce_csrf_checks=True)
    other.get("/lazy/")
    assert (
        other.post(
            "/lazy/",
            json.dumps({"view_id": ids[0]}),
            content_type="application/json",
            HTTP_X_DJUST_EVENT="djust_lazy_mount",
            HTTP_X_CSRFTOKEN=other.cookies[settings.CSRF_COOKIE_NAME].value,
        ).status_code
        == 400
    )


class DeniedChild(Child):
    permission_required = "auth.change_user"


class ObjectDeniedChild(Child):
    def get_object(self):
        return object()

    def has_object_permission(self, request, obj):
        return False


def render(source, state=None, dirs=None):
    rust = RustLiveView(source, dirs or [])
    rust.update_state(state or {})
    html, spans = rust.render_with_provenance()
    return html, spans, authored_lazy_elements(html, spans)


@pytest.mark.parametrize(
    "source,state,count",
    [
        (TAG, {}, 1),
        (TAG.replace("dj-view", "DJ-VIEW").replace("dj-lazy", "DJ-LAZY"), {}, 1),
        ("{{ forged|safe }}" + TAG, {"forged": TAG}, 1),
        (TAG + "{{ forged|safe }}", {"forged": TAG}, 1),
        (TAG + "{{ forged|safe }}" + TAG, {"forged": TAG}, 2),
        ("{{ forged|safe }}", {"forged": TAG}, 0),
        ("{% autoescape off %}{{ forged }}{% endautoescape %}", {"forged": TAG}, 0),
        ("<!--" + TAG + "-->", {}, 0),
        ('<script>let s="' + TAG + '";</script>', {}, 0),
        ("<style>" + TAG + "</style>", {}, 0),
        ("<textarea>" + TAG + "</textarea>", {}, 0),
        ("<template>" + TAG + "</template>", {}, 0),
        ("<div title='" + TAG + "'></div>", {}, 0),
        (
            "<div title='" + TAG + '\' dj-view="{{ path }}" dj-lazy></div>',
            {"path": MOD + ".Child"},
            0,
        ),
        ("{% filter force_escape %}" + TAG + "{% endfilter %}", {}, 0),
        ("{% filter striptags %}" + TAG + "{% endfilter %}", {}, 0),
        ("{% filter lower %}" + TAG + "{% endfilter %}", {}, 0),
        ("{% if yes %}" + TAG + "{% endif %}", {"yes": True}, 1),
        ("{% if yes %}" + TAG + "{% endif %}", {"yes": False}, 0),
        ("{% for x in xs %}" + TAG + "{% endfor %}", {"xs": [1, 2, 3]}, 3),
        (
            'é<div dj-view="' + MOD + '.Child" class="{{ extra }}" dj-lazy="hover"></div>',
            {"extra": "é"},
            1,
        ),
        ('<div dj-view="{{ path }}" dj-lazy></div>', {"path": MOD + ".Child"}, 0),
        ('<div dj-view="' + MOD + '.Child" dj-lazy="{{ mode }}"></div>', {"mode": "hover"}, 0),
        (
            '<div {{ attrs|safe }} dj-view="' + MOD + '.Child" dj-lazy></div>',
            {"attrs": 'dj-view="forged.Child"'},
            0,
        ),
        (
            '<div dj-view="' + MOD + '.Child" dj-lazy {{ attrs|safe }}></div>',
            {"attrs": 'dj-view="forged.Child"'},
            1,
        ),
    ],
)
def test_contract_matrix(source, state, count):
    html, spans, found = render(source, state)
    assert len(found) == count, (html, spans, found)
    for start, end, path, trigger in found:
        assert html.encode()[start:end].startswith(b"<div")
        assert path == MOD + ".Child"


def test_includes_and_blocks_extends(tmp_path):
    (tmp_path / "child.html").write_text(TAG)
    (tmp_path / "base.html").write_text("<main>{% block body %}{% endblock %}</main>")
    source = '{% extends "base.html" %}{% block body %}{% for x in xs %}{% if x %}{% include "child.html" %}{% endif %}{% endfor %}{% endblock %}'
    assert len(render(source, {"xs": [1, 0, 2]}, [str(tmp_path)])[2]) == 2


@pytest.mark.parametrize(
    "expr,count", [("block.super", 1), ("block.super|safe", 0), ("block.super|lower", 0)]
)
def test_super_is_composed_but_filtered_super_is_a_value(tmp_path, expr, count):
    (tmp_path / "base.html").write_text("<main>{% block body %}" + TAG + "{% endblock %}</main>")
    source = '{% extends "base.html" %}{% block body %}{{ ' + expr + " }}{% endblock %}"
    assert len(render(source, dirs=[str(tmp_path)])[2]) == count


def test_reentrant_and_parallel_results_do_not_share_metadata():
    first = render(TAG)
    second = render("plain")
    assert len(first[2]) == 1 and second[2] == []
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: render(TAG if i % 2 else "plain"), range(20)))
    assert [len(r[2]) for r in results] == [i % 2 for i in range(20)]


def test_normalizer_restores_only_its_owned_placeholder_not_safe_payload_text():
    from djust._internal.render.render_provenance import RenderedHTML

    html, spans, _ = render(
        "{{ forged|safe }}<pre>" + TAG + "</pre>{{ forged|safe }}",
        {"forged": "__PRESERVED_BLOCK_0__"},
    )
    normalized = Page()._strip_comments_and_whitespace(RenderedHTML(html, tuple(spans)))
    assert len(authored_lazy_elements(normalized, list(normalized.spans))) == 1
    assert normalized.count("__PRESERVED_BLOCK_0__") == 2


def request(method, session, body=None, user=None, tenant=None):
    factory = RequestFactory()
    req = (
        factory.get("/lazy/")
        if method == "get"
        else factory.post("/lazy/", json.dumps(body), content_type="application/json")
    )
    req.META["HTTP_X_TENANT"] = tenant
    # An explicit child's identity is bound to the request's tenant object (TenantMiddleware's).
    req.tenant = TenantInfo(tenant) if tenant else None
    req.session = session
    req.user = user or AnonymousUser()
    return req


def get_ids(session, cls=Page, user=None, tenant=None):
    session = SessionStore(
        session.session_key
    )  # a fresh read: it must not overwrite saved child state
    response = cls.as_view()(request("get", session, user=user, tenant=tenant))
    assert response.status_code == 200, response.content
    session.save()
    return re.findall(r'data-djust-lazy-id="([^"]+)"', response.content.decode())


def post(session, view_id, event="inc", cls=Page, user=None, tenant=None):
    # A fresh read of the stored session per request, as a browser's would be.
    session = SessionStore(session.session_key)
    response = cls.as_view()(
        request("post", session, {"event": event, "params": {"view_id": view_id}}, user, tenant)
    )
    session.save()
    return response


@pytest.mark.django_db
def test_http_two_instances_retain_public_and_private_state_and_mount_on_trigger():
    session = SessionStore()
    session.create()
    Child.mounts = 0
    ids = get_ids(session)
    assert len(ids) == 2 and len(set(ids)) == 2
    assert Child.mounts == 0
    assert get_ids(SessionStore(session.session_key)) == ids
    for view_id, event, expected in [
        (ids[0], "djust_lazy_mount", 0),
        (ids[1], "djust_lazy_mount", 0),
        (ids[0], "inc", 1),
        (ids[1], "inc", 1),
        (ids[0], "inc", 2),
    ]:
        response = post(SessionStore(session.session_key), view_id, event)
        assert response.status_code == 200, response.content
        data = json.loads(response.content)
        assert data["view_id"] == view_id and legacy_type(data) == "embedded_update"
        assert re.search(r'class="count"[^>]*>' + str(expected) + "</span>", data["html"]), data


@pytest.mark.django_db
def test_other_session_and_forged_ids_are_refused():
    a, b = SessionStore(), SessionStore()
    a.create()
    b.create()
    ids = get_ids(a)
    assert not set(ids) & set(get_ids(b))
    for value in (ids[0], "lazy_000000000000", MOD + ".Child"):
        assert post(b, value).status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("view", [DeniedChild, ObjectDeniedChild])
def test_registration_applies_child_auth_and_object_permission(view):
    class DeniedPage(Page):
        template = (
            '<div dj-root><div dj-view="' + MOD + "." + view.__name__ + '" dj-lazy></div></div>'
        )

    session = SessionStore()
    session.create()
    ids = get_ids(session, DeniedPage)
    if view is DeniedChild:
        assert ids == []
    else:
        assert len(ids) == 1
        assert post(session, ids[0], "djust_lazy_mount", DeniedPage).status_code == 403


class TenantChild(Child):
    count = state(0, persist="server")  # inherited grants must be redeclared

    def get_state_key_prefix(self):
        return self.request.META.get("HTTP_X_TENANT")


class TenantPage(Page):
    template = '<div dj-root><div dj-view="' + MOD + '.TenantChild" dj-lazy></div></div>'

    def get_state_key_prefix(self):
        return self.request.META.get("HTTP_X_TENANT")


class ResolvedTenantChild(TenantMixin, Child):
    tenant_required = True
    count = state(0, persist="server")  # inherited grants must be redeclared

    def resolve_tenant(self, request):
        value = request.META.get("HTTP_X_TENANT")
        return TenantInfo(value) if value else None


@pytest.mark.django_db
def test_child_tenant_resolves_before_mount_and_unresolved_child_is_refused():
    class ChildTenantPage(Page):
        template = (
            '<div dj-root><div dj-view="' + MOD + '.ResolvedTenantChild" dj-lazy></div></div>'
        )

    session = SessionStore()
    session.create()
    assert get_ids(session, ChildTenantPage) == []
    a = get_ids(session, ChildTenantPage, tenant="A")
    b = get_ids(session, ChildTenantPage, tenant="B")
    assert a and b and a != b
    assert post(session, a[0], cls=ChildTenantPage, tenant="B").status_code == 400
    # One binding counts on; the other starts from its own zero (state is not shared).
    for ids, tenant, count in [(a, "A", 1), (a, "A", 2), (b, "B", 1)]:
        response = post(session, ids[0], cls=ChildTenantPage, tenant=tenant)
        assert response.status_code == 200, response.content
        assert re.search(
            r'class="count"[^>]*>' + str(count) + "</span>", json.loads(response.content)["html"]
        )


@pytest.mark.django_db
def test_same_session_user_and_tenant_bindings_do_not_share_state(django_user_model):
    session = SessionStore()
    session.create()
    first = django_user_model.objects.create_user(username="lazy-first")
    second = django_user_model.objects.create_user(username="lazy-second")
    a = get_ids(session, user=first)
    b = get_ids(session, user=second)
    assert not set(a) & set(b)
    assert post(session, a[0], user=second).status_code == 400
    ta = get_ids(session, TenantPage, first, "tenant:A")
    tb = get_ids(session, TenantPage, first, "tenant:B")
    assert ta and tb and ta != tb
    assert post(session, ta[0], cls=TenantPage, user=first, tenant="tenant:B").status_code == 400
    assert get_ids(session, TenantPage, first) == []
    for ids, tenant, count in [(ta, "tenant:A", 1), (ta, "tenant:A", 2), (tb, "tenant:B", 1)]:
        response = post(session, ids[0], cls=TenantPage, user=first, tenant=tenant)
        assert response.status_code == 200, response.content
        assert re.search(
            r'class="count"[^>]*>' + str(count) + "</span>", json.loads(response.content)["html"]
        )


def test_nested_renderer_callback_cannot_grant_its_output_authority():
    from django.utils.safestring import mark_safe

    from djust._rust import register_tag_handler, unregister_tag_handler

    class Nested:
        def render(self, args, context):
            inner = render(TAG)
            assert len(inner[2]) == 1
            assert render("plain")[2] == []
            return mark_safe(inner[0])

    register_tag_handler("lazy_nested_3252", Nested())
    try:
        result = render(TAG + "{% lazy_nested_3252 %}" + TAG)
        assert len(result[2]) == 2  # Balanced custom output grants no authority of its own.
    finally:
        unregister_tag_handler("lazy_nested_3252")


@pytest.mark.django_db
@pytest.mark.parametrize("forged,count", [(TAG, 3), ("plain é", 3)])
def test_rendered_page_loop_keys_and_safe_forgery_counts(forged, count):
    class LoopPage(Page):
        template = (
            "<div dj-root>{{ forged|safe }}{% for n in numbers %}"
            + TAG
            + "{% endfor %}{{ forged|safe }}</div>"
        )
        forged = state("")
        numbers = state(default_factory=list)

        def mount(self, request, **kwargs):
            self.forged = forged
            self.numbers = [1, 2, 3]

    session = SessionStore()
    session.create()
    ids = get_ids(session, LoopPage)
    assert len(ids) == count and len(set(ids)) == count
    assert get_ids(session, LoopPage) == ids


@pytest.mark.django_db
def test_http_registration_from_inherited_page_shell_and_included_root(tmp_path, settings):
    settings.TEMPLATES = [
        {
            "BACKEND": "djust.template.backend.DjustTemplateBackend",
            "DIRS": [str(tmp_path)],
            "APP_DIRS": True,
        }
    ]
    (tmp_path / "base3252.html").write_text(
        "<html><head></head><body>" + TAG + "{% block body %}{% endblock %}</body></html>"
    )
    (tmp_path / "included3252.html").write_text(
        '<div dj-view="' + MOD + '.Child" class="{{ extra }}" dj-lazy="click"></div>'
    )
    (tmp_path / "page3252.html").write_text(
        '{% extends "base3252.html" %}{% block body %}<div dj-root>{% for n in numbers %}{% if n %}{% include "included3252.html" %}{% endif %}{% endfor %}</div>{% endblock %}'
    )

    class FilePage(Page):
        template = None
        template_name = "page3252.html"
        numbers = state(default_factory=list)

        def mount(self, request, **kwargs):
            self.numbers = [1, 0, 2]
            self.extra = "é"

    session = SessionStore()
    session.create()
    ids = get_ids(session, FilePage)
    assert len(ids) == 3 and len(set(ids)) == 3
    for view_id in ids:
        response = post(session, view_id, cls=FilePage)
        assert response.status_code == 200, response.content
        assert re.search(r'class="count"[^>]*>1</span>', json.loads(response.content)["html"])


@pytest.mark.parametrize(
    "source,payload,count",
    [
        (
            '<!-- usage: <div dj-view="' + MOD + '.Child" dj-lazy data-q="{{ q|safe }}"> -->',
            "--><div dj-view=" + MOD + '.Evil dj-lazy z=a"b c=x',
            0,
        ),
        (
            "<script>var t = '<div dj-view=\""
            + MOD
            + '.Child" dj-lazy data-q="{{ q|safe }}"></div>\';</script>',
            "</script><div dj-view=" + MOD + '.Evil dj-lazy z=a"b c=x',
            0,
        ),
        (
            TAG + '<!-- <div dj-view="' + MOD + '.Child" dj-lazy data-q="{{ q|safe }}"> -->',
            "--><div dj-view=" + MOD + '.Child dj-lazy z=a"b c=x',
            1,
        ),
        (
            '<!-- <div dj-view="' + MOD + '.Child" dj-lazy data-q="{{ q|safe }}"> -->',
            "--><div dj-view=" + MOD + '.Child dj-lazy=hover z=a"b c=x',
            0,
        ),
        (
            "<p title='<div dj-view=\"" + MOD + '.Child" dj-lazy data-q="{{ q|safe }}">\'></p>',
            "'><div dj-view=" + MOD + '.Evil dj-lazy z=a"b c=x',
            0,
        ),
    ],
)
def test_probe4_tokens_cannot_borrow_another_tag_authored_ranges(source, payload, count):
    html, spans, found = render(source, {"q": payload})
    assert len(found) == count, (html, spans, found)
    assert all(path == MOD + ".Child" and trigger == "" for _, _, path, trigger in found)


class Evil(Child):
    mounts = 0
    count = state(0, persist="server")  # inherited grants must be redeclared


@pytest.mark.django_db
def test_http_probe4_mount_is_refused():
    class ForgedPage(Page):
        template = (
            "<div dj-root><script>var t = '<div dj-view=\""
            + MOD
            + '.Child" dj-lazy data-q="{{ q|safe }}"></div>\';</script></div>'
        )
        q = state("")

        def mount(self, request, **kwargs):
            self.q = "</script><div dj-view=" + MOD + '.Evil dj-lazy z=a"b c=x'

    session = SessionStore()
    session.create()
    Evil.mounts = 0
    assert get_ids(session, ForgedPage) == []
    for address in ("lazy_000000000000", MOD + ".Evil"):
        assert post(session, address, "djust_lazy_mount", ForgedPage).status_code == 400
    assert Evil.mounts == 0


@pytest.mark.django_db
@pytest.mark.parametrize("tag", [TAG, TAG.replace(" dj-view", ' class="{{ extra }}" dj-view')])
def test_conditional_container_identity_keeps_the_remaining_childs_address(tag):
    class ConditionalPage(Page):
        template = "<div dj-root>{% if first %}" + tag + "{% endif %}" + tag + "</div>"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["first"] = self.request.session.get("show_first", True)
            return context

    session = SessionStore()
    session.create()
    ids = get_ids(session, ConditionalPage)
    assert len(ids) == 2
    for _ in range(5):
        assert post(session, ids[0], cls=ConditionalPage).status_code == 200
    assert post(session, ids[1], cls=ConditionalPage).status_code == 200
    session = SessionStore(session.session_key)
    session["show_first"] = False
    session.save()
    assert get_ids(session, ConditionalPage) == [ids[1]]
    response = post(session, ids[1], cls=ConditionalPage)
    assert response.status_code == 200
    # The address survives the removal of its sibling. An explicit child's state belongs to
    # one page load, so the new page's child starts from zero.
    assert re.search(r'class="count"[^>]*>1</span>', json.loads(response.content)["html"])
    assert post(session, ids[0], cls=ConditionalPage).status_code == 400


@pytest.mark.django_db
def test_html5_survival_runs_once_per_http_render(monkeypatch):
    from djust import _rust

    original = _rust.authored_lazy_elements
    calls = []

    def counted(*args):
        calls.append(args[0])
        return original(*args)

    monkeypatch.setattr(_rust, "authored_lazy_elements", counted)
    session = SessionStore()
    session.create()
    ids = get_ids(session)
    assert len(calls) == 1
    assert post(session, ids[0], "djust_lazy_mount").status_code == 200
    assert len(calls) == 2


@pytest.mark.django_db
def test_wrapper_pages_do_not_emit_unmountable_lazy_ids(tmp_path, settings):
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [str(tmp_path)],
            "APP_DIRS": True,
        }
    ]
    (tmp_path / "wrapper3252.html").write_text(
        "<html><body>{{ liveview_content|safe }}</body></html>"
    )

    class WrappedPage(Page):
        wrapper_template = "wrapper3252.html"

    session = SessionStore()
    session.create()
    assert get_ids(session, WrappedPage) == []
    assert post(session, "lazy_000000000000", "djust_lazy_mount", WrappedPage).status_code == 400


def test_compiled_template_tree_gates_tracking(tmp_path):
    from djust._internal.render.render_provenance import _needs_provenance

    dirs = (str(tmp_path),)
    (tmp_path / "plain.html").write_text("<p>This includes prose that extends an idea.</p>")
    (tmp_path / "lazy.html").write_text(TAG)
    (tmp_path / "base.html").write_text("<main>{% block body %}{% endblock %}</main>")
    assert not _needs_provenance("<p>include extends dj-lazy</p>", dirs)
    assert not _needs_provenance('{% include "plain.html" %}', dirs)
    assert not _needs_provenance(
        '{% extends "base.html" %}{% block body %}ordinary{% endblock %}', dirs
    )
    assert _needs_provenance('{% include "lazy.html" %}', dirs)
    (tmp_path / "base.html").write_text(TAG + "{% block body %}{% endblock %}")
    assert _needs_provenance(
        '{% extends "base.html" %}{% block body %}ordinary{% endblock %}', dirs
    )
    rust = RustLiveView("{% include selected %}", list(dirs))
    rust.update_state({"selected": "plain.html"})
    assert rust.render_lazy_html()[1:] == ([], [])
    rust.update_state({"selected": "lazy.html"})
    html, spans, origins = rust.render_lazy_html()
    assert spans and origins and len(authored_lazy_elements(html, spans)) == 1


@pytest.mark.parametrize(
    "source,state,expected",
    [
        ('{% include chosen|default:"lazy.html" %}', {}, 1),
        ("{% include chosen %}", {"chosen": ["missing.html", "lazy.html"]}, 1),
        ("{% include chosen %}", {"chosen": ["plain.html", "lazy.html"]}, 0),
        ('{% include "selector.html" with target="lazy.html" only %}', {}, 1),
        ('{% extends "overridden.html" %}{% block body %}ordinary{% endblock %}', {}, 0),
    ],
)
def test_resolved_template_plan_uses_selection_bindings_and_overrides(
    tmp_path, source, state, expected
):
    (tmp_path / "lazy.html").write_text(TAG)
    (tmp_path / "plain.html").write_text("ordinary")
    (tmp_path / "selector.html").write_text("{% include target %}")
    (tmp_path / "overridden.html").write_text(
        "<main>{% block body %}" + TAG + "{% endblock %}</main>"
    )
    rust = RustLiveView(source, [str(tmp_path)])
    rust.update_state(state)
    html, spans, origins = rust.render_lazy_html()
    assert len(authored_lazy_elements(html, spans)) == expected
    if not expected:
        assert spans == origins == []


def test_utf8_slicing_and_batched_composition_keep_original_node_offsets():
    from djust._internal.render.render_provenance import RenderedHTML, join

    html = RenderedHTML("é🙂<div>", ((0, 11),), origins=((0, 11, 10, "node"),))
    part = html[1:]
    assert part.byte_length == 9
    assert part.spans == ((0, 9),)
    assert part.origins == ((0, 9, 12, "node"),)
    combined = join(("π", part, "!"))
    assert combined.spans == ((2, 11),)
    assert combined.origins == ((2, 11, 12, "node"),)
    assert combined.byte_length == len(str(combined).encode())
    assert combined.char_offset(6) == 2


@pytest.mark.django_db
def test_old_occurrence_address_is_refused():
    from djust.mixins.sticky import _child_identity

    session = SessionStore()
    session.create()
    ids = get_ids(session)
    session = SessionStore(session.session_key)
    old = "lazy_" + _child_identity(
        MOD + ".Child",
        {
            "page": MOD + ".Page",
            "path": "/lazy/",
            "session": session["_djust_lazy_binding"],
            "user": "None",
            "child_tenant": "",
            "repeat": 1,
        },
    )
    assert old not in ids
    assert post(session, old, "djust_lazy_mount").status_code == 400


@pytest.mark.parametrize(
    "middle",
    [
        "<table>\n<tr><td>é 🙂</td>\n<td>  text  </td></tr>\n</table>",
        '<script>const s = "<!-- literal -->";\n// keep newline\nlet x = 1;</script>',
        "<style>/* <!-- literal --> */\np { white-space: pre; }</style>",
        "<pre>é\n  🙂</pre>\n<code> x  y </code>\n<textarea>a\n b</textarea>",
        "<!-- removed --><b>é</b> \n <i>🙂</i>",
        # A raw-text block inside a later preserved block, and page text that
        # spells the placeholder: the plain path now restores both as the
        # tracked path always did.
        "<pre> a\n <script>\n x  y\n</script>\n</pre>\n<textarea> <style>p {}</style> </textarea>",
        "<p>__PRESERVED_BLOCK_0__ and __PRESERVED_<!-- c -->BLOCK_1__</p>\n<pre> z </pre>",
    ],
)
def test_tracked_normalization_is_byte_identical_and_keeps_real_container_authority(middle):
    from djust._internal.render.render_provenance import RenderedHTML

    html, spans, _ = render(TAG + middle + TAG)
    page = Page()
    plain = page._strip_comments_and_whitespace(html)
    tracked = page._strip_comments_and_whitespace(RenderedHTML(html, tuple(spans)))
    assert tracked == plain
    assert len(authored_lazy_elements(tracked, list(tracked.spans))) == 2


@pytest.mark.django_db
def test_conditional_loop_container_identity_uses_original_loop_index_path():
    class ConditionalLoopPage(Page):
        template = (
            "<div dj-root>{% for n in numbers %}{% if n %}" + TAG + "{% endif %}{% endfor %}</div>"
        )

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["numbers"] = self.request.session.get("numbers", [1, 1, 1])
            return context

    session = SessionStore()
    session.create()
    ids = get_ids(session, ConditionalLoopPage)
    assert len(ids) == 3
    for _ in range(4):
        assert post(session, ids[0], cls=ConditionalLoopPage).status_code == 200
    assert post(session, ids[1], cls=ConditionalLoopPage).status_code == 200
    session = SessionStore(session.session_key)
    session["numbers"] = [0, 1, 1]
    session.save()
    assert get_ids(session, ConditionalLoopPage) == ids[1:]
    response = post(session, ids[1], cls=ConditionalLoopPage)
    assert response.status_code == 200
    assert re.search(r'class="count"[^>]*>1</span>', json.loads(response.content)["html"])
    assert post(session, ids[0], cls=ConditionalLoopPage).status_code == 400
