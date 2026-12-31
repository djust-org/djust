"""Completed full-page versus live-root ownership and storage reconciliation."""

import copy

import django
import pytest
from django.contrib.sessions.backends.db import SessionStore

from djust import LiveView, event_handler
from djust._internal.exposure.core import ExposureError
from djust._internal.exposure.child_persistence import save_child_states
from djust._internal.exposure.children import child_state_key
from djust.decorators import state
from djust.tests._frames import legacy_type
from djust.tests.test_exposure_child_mount import MountChild, make_request


class ShellChild(MountChild):
    exposure_policy = "explicit"  # as test_exposure_child_mount.MountChild, which it subclasses
    sticky_id = "shell"
    count = state(1, persist="server")
    secret = state("SERVER_SENTINEL", persist="server")
    template = "<div>Shell={{ count }}</div>"


class RootChild(MountChild):
    exposure_policy = "explicit"  # as test_exposure_child_mount.MountChild, which it subclasses
    sticky_id = "root"
    count = state(1, persist="server")
    secret = state("SERVER_SENTINEL", persist="server")
    template = "<div>Root={{ count }}</div>"

    @event_handler()
    def hide_leaf(self):
        self.count = 2


class LeafChild(RootChild):
    count = state(1, persist="server")
    secret = state("SERVER_SENTINEL", persist="server")
    template = "<div>Leaf={{ count }}</div>"


class Page(LiveView):
    exposure_policy = "explicit"
    template_name = "child_prune_page.html"
    show_root = state(True, persist="server")
    show_shell = state(True, persist="server")

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            show_root=self.show_root, show_shell=self.show_shell, **kwargs
        )


@pytest.fixture(autouse=True)
def staged(monkeypatch, settings, tmp_path, db):
    monkeypatch.setattr(LiveView, "_validate_exposure_configuration", lambda self: None)
    settings.DJUST_LIVE_RENDER_ALLOWED_MODULES = [__name__, MountChild.__module__]
    templates = copy.deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"] = [str(tmp_path), *templates[0].get("DIRS", [])]
    settings.TEMPLATES = templates
    (tmp_path / "child_prune_base.html").write_text(
        "{% load live_tags %}<html><body>{% if show_shell %}{% live_render "
        f'"{__name__}.ShellChild" sticky=True %}}'
        "{% endif %}{% block main %}{% endblock %}</body></html>"
    )
    (tmp_path / "child_prune_page.html").write_text(
        '{% extends "child_prune_base.html" %}{% load live_tags %}{% block main %}'
        "<div dj-root>{% if show_root %}{% live_render "
        f'"{__name__}.RootChild" sticky=True %}}'
        "{% endif %}</div>{% endblock %}"
    )


def mounted(rf):
    page = Page()
    request = make_request(rf, SessionStore())
    page.request = request
    page.get_template()
    html = page.render_full_template(request)
    assert "Shell=1" in html and "Root=1" in html
    page.render_with_diff(request)
    page._cached_context = None
    save_child_states(page, request)
    return page, request


def test_root_update_prunes_root_child_but_retains_shell(rf):
    page, request = mounted(rf)
    root = page._get_child_view("root")
    shell = page._get_child_view("shell")
    assert page._explicit_child_render_regions["shell"][1] == "shell"
    page.show_root = False
    html, _, _ = page.render_with_diff(request)
    assert "Root=1" not in html
    assert page._get_child_view("root") is None
    assert root._djust_child_disposed
    assert page._get_child_view("shell") is shell
    save_child_states(page, request)
    stored = SessionStore(request.session.session_key).load()
    assert child_state_key(request.path, ("root",)) not in stored
    assert child_state_key(request.path, ("shell",)) in stored


def test_fresh_root_only_render_does_not_prune_stored_shell_scope(rf):
    _, original = mounted(rf)
    request = make_request(rf, SessionStore(original.session.session_key))
    page = Page()
    page.request = request
    page.show_root = False
    page.render_with_diff(request)
    save_child_states(page, request)
    stored = SessionStore(request.session.session_key).load()
    assert child_state_key(request.path, ("root",)) not in stored
    assert child_state_key(request.path, ("shell",)) in stored


def test_explicit_unregister_of_known_shell_does_prune_its_state(rf):
    page, request = mounted(rf)
    shell = page._get_child_view("shell")
    page._unregister_child("shell")
    assert shell._djust_child_disposed
    assert "shell" not in page._explicit_child_render_regions
    save_child_states(page, request)
    stored = SessionStore(request.session.session_key).load()
    assert child_state_key(request.path, ("shell",)) not in stored
    assert child_state_key(request.path, ("root",)) in stored


def test_an_inheritance_failure_raises_instead_of_rendering_a_fragment(rf, monkeypatch):
    """2.0: there is no fragment-only fallback left to prune from."""
    from djust import _rust

    _, original = mounted(rf)

    def unsupported(*args, **kwargs):
        raise RuntimeError("inheritance unavailable")

    monkeypatch.setattr(_rust, "resolve_template_inheritance", unsupported)
    # The mount above kept this class's get_template() result (#4299).
    from djust._internal.render.render_caches import clear_render_caches

    clear_render_caches()
    request = make_request(rf, SessionStore(original.session.session_key))
    page = Page()
    page.request = request
    page.show_root = False
    with pytest.raises(RuntimeError, match="could not resolve template inheritance"):
        page.get_template()


def test_failed_full_render_does_not_commit_nested_prune_plans(rf, monkeypatch):
    page, request = mounted(rf)
    root = page._get_child_view("root")
    before = SessionStore(request.session.session_key).load()
    page.show_root = False

    def broken(self, **kwargs):
        raise ExposureError("RENDER_SECRET_SENTINEL")

    monkeypatch.setattr(ShellChild, "get_context_data", broken)
    with pytest.raises((ExposureError, RuntimeError)):
        page.render_full_template(request)
    assert page._get_child_view("root") is root
    assert not getattr(root, "_djust_child_disposed", False)
    assert SessionStore(request.session.session_key).load() == before


def test_full_render_prunes_only_its_route(rf):
    page, request = mounted(rf)
    other = Page()
    other_request = make_request(rf, request.session, path="/other/")
    other.request = other_request
    other.get_template()
    other.render_full_template(other_request)
    save_child_states(other, other_request)
    other_keys = {child_state_key("/other/", (slot,)) for slot in ("root", "shell")}
    page.show_root = page.show_shell = False
    page.render_full_template(request)
    save_child_states(page, request)
    stored = SessionStore(request.session.session_key).load()
    assert other_keys <= stored.keys()
    assert all(child_state_key(request.path, (slot,)) not in stored for slot in ("root", "shell"))


def test_markup_without_a_child_renderer_cannot_retain_removed_slot(rf):
    page, request = mounted(rf)
    child = page._get_child_view("root")
    page._rust_view.update_template(
        '<div dj-root><div data-djust-embedded="root">not a component</div></div>'
    )
    page.render_with_diff(request)
    assert page._get_child_view("root") is None
    assert child._djust_child_disposed


def test_unregistered_markup_wrapper_cannot_hide_a_real_child(rf):
    page, request = mounted(rf)
    root = page._get_child_view("root")
    page._rust_view.update_template(
        '<div dj-root><div data-djust-embedded="not-a-component">{% load live_tags %}'
        "{% live_render " + f'"{__name__}.RootChild" sticky=True %}}' + "</div></div>"
    )
    page.render_with_diff(request)
    assert page._get_child_view("root") is root
    assert not getattr(root, "_djust_child_disposed", False)


@pytest.mark.parametrize("container", ["textarea", "template"])
def test_inert_markup_does_not_keep_a_rendered_child_alive(rf, container):
    from django.template import Context, Template

    from djust._internal.render.child_rendering import reconcile_child_render

    page, request = mounted(rf)
    root = page._get_child_view("root")

    @reconcile_child_render()
    def render_inert(owner):
        child_html = Template(
            "{% load live_tags %}{% live_render " + f'"{__name__}.RootChild" sticky=True %}}'
        ).render(Context({"view": owner, "request": request}))
        return f"<div dj-root><{container}>{child_html}</{container}></div>"

    render_inert(page)
    assert page._get_child_view("root") is None
    assert root._djust_child_disposed


def test_nested_same_named_slot_is_disposed_with_its_owner(rf, monkeypatch):
    monkeypatch.setattr(
        RootChild,
        "template",
        "{% load live_tags %}{% live_render " + f'"{__name__}.LeafChild" sticky=True %}}',
    )
    page = Page()
    request = make_request(rf, SessionStore())
    page.request = request
    page.get_template()
    page.render_full_template(request)
    page.render_with_diff(request)
    page._cached_context = None
    root = page._get_child_view("root")
    leaf = root._get_child_view("root")
    assert leaf is not None
    save_child_states(page, request)
    page.show_root = False
    page.render_with_diff(request)
    save_child_states(page, request)
    assert root._djust_child_disposed and leaf._djust_child_disposed
    assert root._explicit_child_render_regions == {}
    stored = SessionStore(request.session.session_key).load()
    assert child_state_key(request.path, ("root",)) not in stored
    assert child_state_key(request.path, ("root", "root")) not in stored


def test_late_parent_render_error_leaves_pending_nested_removal_uncommitted(rf, monkeypatch):
    monkeypatch.setattr(
        RootChild,
        "template",
        "{% load live_tags %}{% if count == 1 %}{% live_render "
        + f'"{__name__}.LeafChild" sticky=True %}}'
        + "{% endif %}",
    )
    page = Page()
    request = make_request(rf, SessionStore())
    page.request = request
    page.get_template()
    page.render_full_template(request)
    root = page._get_child_view("root")
    leaf = root._get_child_view("root")
    root.count = 2

    def broken(self, **kwargs):
        raise ExposureError("RENDER_SECRET_SENTINEL")

    monkeypatch.setattr(ShellChild, "get_context_data", broken)
    with pytest.raises((ExposureError, RuntimeError)):
        page.render_full_template(request)
    assert root._get_child_view("root") is leaf
    assert not getattr(leaf, "_djust_child_disposed", False)


@pytest.mark.parametrize(
    "malformed",
    [
        {"version": 2, "paths": [], "shell_paths": []},
        {"version": 1, "paths": ["_auth_user_id"], "shell_paths": []},
        {"version": 1, "paths": [["root"]], "shell_paths": [["unknown"]]},
    ],
)
def test_invalid_index_does_not_delete_session_entries(rf, malformed):
    from djust._internal.state.child_state_index import _index_key

    page, request = mounted(rf)
    request.session[_index_key(request.path)] = malformed
    request.session.save()
    before = SessionStore(request.session.session_key).load()
    page.show_root = page.show_shell = False
    page.render_full_template(request)
    with pytest.raises(ExposureError, match="persistence unavailable"):
        save_child_states(page, request)
    assert SessionStore(request.session.session_key).load() == before


def test_index_cannot_supply_an_arbitrary_deletion_key(rf):
    from djust._internal.state.child_state_index import _index_key

    page, request = mounted(rf)
    unrelated = child_state_key("/other/", ("root",))
    request.session[unrelated] = "OTHER_ROUTE_SENTINEL"
    request.session["_auth_user_id"] = "AUTH_SENTINEL"
    request.session[_index_key(request.path)] = {
        "version": 1,
        "paths": [[unrelated], ["_auth_user_id"]],
        "shell_paths": [],
    }
    request.session.save()
    page.show_root = page.show_shell = False
    page.render_full_template(request)
    save_child_states(page, request)
    stored = SessionStore(request.session.session_key).load()
    assert stored[unrelated] == "OTHER_ROUTE_SENTINEL"
    assert stored["_auth_user_id"] == "AUTH_SENTINEL"


def test_failed_prune_flush_restores_local_entries_and_modified_flag(rf, monkeypatch):
    page, request = mounted(rf)
    before = dict(request.session.items())
    page.show_root = page.show_shell = False
    page.render_full_template(request)
    request.session.modified = False

    def failed_save(self, *args, **kwargs):
        raise OSError("STORAGE_SECRET_SENTINEL")

    # The store fails, whichever object writes (a merging save writes through
    # a store object of its own, #3347).
    monkeypatch.setattr(type(request.session), "save", failed_save)
    with pytest.raises(ExposureError, match="persistence unavailable"):
        save_child_states(page, request)
    assert dict(request.session.items()) == before
    assert request.session.modified is False
    assert SessionStore(request.session.session_key).load() == before


@pytest.fixture
async def close_pruning_worker_connections(transactional_db):
    """Release connections opened by routed-event session storage on the async worker."""
    from asgiref.sync import sync_to_async
    from django.db import connections
    from django.db.backends.base.base import BaseDatabaseWrapper

    def snapshot():
        return {
            id(conn): conn.connection is not None for conn in connections.all(initialized_only=True)
        }

    def close_new_connections(before):
        for conn in connections.all(initialized_only=True):
            if conn.connection is None or before.get(id(conn), False):
                continue
            if conn.vendor == "sqlite" and conn.is_in_memory_db():
                BaseDatabaseWrapper.close(conn)
            else:
                conn.close()

    before = await sync_to_async(snapshot)()
    yield
    await sync_to_async(close_new_connections)(before)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("close_pruning_worker_connections")
async def test_child_routed_event_prunes_nested_storage_before_success(rf, monkeypatch):
    from asgiref.sync import sync_to_async
    from django.test import override_settings

    from djust.runtime import ViewRuntime
    from djust.tests.test_runtime_state_save_tt_1894 import MockTransport

    monkeypatch.setattr(
        RootChild,
        "template",
        "{% load live_tags %}{% if count == 1 %}{% live_render "
        + f'"{__name__}.LeafChild" sticky=True %}}'
        + "{% endif %}",
    )
    request = make_request(rf, SessionStore())
    transport = MockTransport()
    await sync_to_async(request.session.create)()
    transport.build_request = lambda: request

    async def fresh(view):
        return make_request(rf, SessionStore(request.session.session_key))

    transport.explicit_event_request = fresh
    runtime = ViewRuntime(transport)
    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        await runtime.dispatch_mount(
            {"type": "mount", "view": __name__ + ".Page", "url": request.path}
        )
    assert not transport.errors, transport.errors
    root = runtime.view_instance._get_child_view("root")
    leaf = root._get_child_view("root")
    await runtime.dispatch_event(
        {"type": "event", "event": "hide_leaf", "params": {"view_id": "root"}}
    )
    assert not transport.errors, transport.errors
    assert leaf._djust_child_disposed
    assert root._get_child_view("root") is None
    assert any(legacy_type(frame) == "embedded_update" for frame in transport.sent)
    stored = await sync_to_async(SessionStore(request.session.session_key).load)()
    assert child_state_key(request.path, ("root", "root")) not in stored
    assert stored[child_state_key(request.path, ("root",))]["state"]["values"]["count"] == 2


def test_a_late_pool_save_of_the_child_tree_after_a_logout_is_dropped(rf):
    """#3247: the child-tree write re-checks its session on the save pool."""
    from djust._internal.state.late_save import LateSaveDropped, detached

    page, request = mounted(rf)
    key = request.session.session_key
    SessionStore(key).flush()  # logout in another request
    page._get_child_view("root").count = 5
    with pytest.raises(LateSaveDropped):
        detached(lambda: save_child_states(page, request))()
    assert not SessionStore().exists(key)
    assert request.session.session_key == key


@pytest.mark.parametrize("root_tag", ["main", "section"])
def test_non_div_page_root_prunes_child_after_removal(rf, tmp_path, root_tag):
    (tmp_path / "child_prune_page.html").write_text(
        '{% extends "child_prune_base.html" %}{% load live_tags %}{% block main %}'
        f"<{root_tag} dj-root>"
        "{% if show_root %}{% live_render "
        f'"{__name__}.RootChild" sticky=True %}}'
        f"{{% endif %}}</{root_tag}>{{% endblock %}}"
    )
    page = Page()
    request = make_request(rf, SessionStore())
    page.request = request
    page.get_template()
    html = page.render_full_template(request)
    assert "Root=1" in html
    child = page._get_child_view("root")
    assert child is not None
    assert page._explicit_child_render_regions["root"][1] == "root"
    page.show_root = False
    page._cached_context = None
    page._sync_done_this_cycle = False
    page.render_with_diff(request)
    assert page._get_child_view("root") is None
    assert child._djust_child_disposed


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 authenticated page-graph rendering")
def test_ignored_root_dom_retains_its_registered_child(rf, tmp_path):
    (tmp_path / "child_prune_page.html").write_text(
        '{% extends "child_prune_base.html" %}{% load live_tags %}{% block main %}'
        '<main dj-root>{% if show_shell %}<div dj-update="ignore">{% if show_root %}'
        '{% live_render "djust.tests.test_exposure_child_pruning.RootChild" sticky=True %}'
        "{% endif %}</div>{% endif %}</main>{% endblock %}"
    )
    page, request = mounted(rf)
    child = page._get_child_view("root")
    assert child is not None
    page.show_root = False
    html, _, _ = page.render_with_diff(request)
    assert "Root=1" in html
    assert page._get_child_view("root") is child
    assert not getattr(child, "_djust_child_disposed", False)
    # Removing the ignore container removes the copied node and its proof too.
    page.show_shell = False
    html, _, _ = page.render_with_diff(request)
    assert "Root=1" not in html
    assert page._get_child_view("root") is None
    assert getattr(child, "_djust_child_disposed", False)


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 authenticated page-graph rendering")
def test_lost_owned_diff_proof_does_not_advance_baseline(rf, monkeypatch):
    import msgpack

    from djust._internal.render.child_rendering import render_view_with_diff

    page, request = mounted(rf)
    before = msgpack.unpackb(page._rust_view.serialize_msgpack(), raw=False)[2:4]
    original = Page.render_with_diff

    def lost(self, *args, **kwargs):
        html, patches, version = original(self, *args, **kwargs)
        return str(html), patches, version

    monkeypatch.setattr(Page, "render_with_diff", lost)
    with pytest.raises(ExposureError, match="proof was lost"):
        render_view_with_diff(page, request)
    assert msgpack.unpackb(page._rust_view.serialize_msgpack(), raw=False)[2:4] == before
    assert page._get_child_view("root") is not None


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 authenticated page-graph rendering")
def test_an_unrendered_replacement_cannot_receive_a_child_event(rf):
    from django.template import Context

    from djust._internal.exposure.children import child_event_adapter
    from djust.templatetags.live_tags import live_render

    page, request = mounted(rf)
    child = page._get_child_view("root")
    assert child_event_adapter(child, page, request, require_delivered=True) is not None
    page._unregister_child("root")
    live_render(
        Context({"view": page, "request": request}),
        "djust.tests.test_exposure_child_pruning.RootChild",
        sticky=True,
    )
    replacement = page._get_child_view("root")
    assert replacement is not None and replacement is not child
    # It is an authorized server-mounted instance, but was not delivered.
    assert child_event_adapter(replacement, page, request) is not None
    with pytest.raises(ExposureError, match="Child event state unavailable"):
        child_event_adapter(replacement, page, request, require_delivered=True)


@pytest.mark.parametrize(
    "opening",
    [
        '<div dj-update="{{ mode }}">',
        "{{ opening|safe }}",
    ],
)
@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 authenticated page-graph rendering")
def test_unauthored_ignore_cannot_retain_child_handlers(rf, tmp_path, monkeypatch, opening):
    import msgpack

    (tmp_path / "child_prune_page.html").write_text(
        '{% extends "child_prune_base.html" %}{% load live_tags %}{% block main %}'
        "<main dj-root>" + opening + "{% if show_root %}"
        '{% live_render "djust.tests.test_exposure_child_pruning.RootChild" sticky=True %}'
        "{% endif %}</div></main>{% endblock %}"
    )
    original = Page.get_context_data

    def context(self, **kwargs):
        return original(self, mode="ignore", opening='<div dj-update="ignore">', **kwargs)

    monkeypatch.setattr(Page, "get_context_data", context)
    page, request = mounted(rf)
    child = page._get_child_view("root")
    before = msgpack.unpackb(page._rust_view.serialize_msgpack(), raw=False)[2:4]
    page.show_root = False
    with pytest.raises(ValueError, match="unauthored ignore boundary"):
        page.render_with_diff(request)
    assert msgpack.unpackb(page._rust_view.serialize_msgpack(), raw=False)[2:4] == before
    assert page._get_child_view("root") is child


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 authenticated page-graph rendering")
def test_preserved_sticky_slot_keeps_its_issued_child_binding(rf):
    from types import SimpleNamespace

    from djust._internal.exposure.children import child_event_adapter

    old, request = mounted(rf)
    child = old._get_child_view("root")
    page = Page()
    page.request = request
    page._ws_consumer = SimpleNamespace(_sticky_preserved={"root": child})
    page.get_template()
    html, _, _ = page.render_with_diff(request)
    assert 'dj-sticky-slot="root"' in html
    assert page._get_child_view("root") is child
    assert child in page._explicit_child_vdom_bindings.values()
    assert child_event_adapter(child, page, request, require_delivered=True) is not None
