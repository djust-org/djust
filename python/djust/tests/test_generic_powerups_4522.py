"""End-to-end tests for GA-8 (#4522): djust.generic power-ups.

Covers:
1. Declarative bulk selection + actions (``actions = [...]``, ``@bulk_action``,
   ``BulkAction``) with per-object authorization and action-level permissions.
2. Optional inline row editing (``list_editable = [...]``) with ``ModelForm``
   validation, ``save_inline_row()`` hook, and per-object authorization.
3. URL-synced modal / drawer create & update (``modal_fields``, ``modal_mode``,
   ``?modal=new`` / ``?modal=edit:<pk>``) with ``live_queries = True`` over
   real WebSocket connections and HTTP fallback.
4. Demo showcase at ``/demos/generic/``.
"""

from __future__ import annotations

import json
import re
import sys

import pytest
from asgiref.sync import sync_to_async
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection
from django.test import Client, override_settings
from django.urls import path

from djust._internal.state import live_queries as _live_queries
from djust.generic import BulkAction, LiveListView, bulk_action
from djust.testing import LiveViewTestClient, open_live_page
from djust.tests.test_generic_views import GenericProject

pytestmark = pytest.mark.django_db(transaction=True)

MOD = __name__


def _external_mark_urgent(view, queryset):
    updated = queryset.update(urgent=True)
    return "Urgent set on %d." % updated


class PowerProjectList(LiveListView):
    model = GenericProject
    list_display = ["name", "status", "urgent", "owner"]
    search_fields = ["name"]
    filter_fields = ["status", "urgent"]
    ordering = ["name"]
    paginate_by = 3

    actions = [
        "mark_done",
        "delete_selected",
        BulkAction(
            name="flag_urgent",
            label="Flag urgent",
            handler=_external_mark_urgent,
            confirm="Flag selected urgent?",
        ),
    ]
    list_editable = ["status", "urgent"]
    modal_fields = ["name", "status", "urgent"]
    modal_mode = "drawer"

    def get_queryset(self):
        return super().get_queryset().exclude(name__startswith="hidden")

    def has_object_permission(self, request, obj):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return True
        if user.is_superuser:
            return True
        return obj.owner_id in (None, user.pk)

    @bulk_action(label="Mark finished")
    def mark_done(self, queryset):
        updated = queryset.update(status="done")
        return "Marked %d finished." % updated

    @bulk_action(label="Delete selected", permission="auth.delete_group")
    def delete_selected(self, queryset):
        count, _ = queryset.delete()
        return "Deleted %d." % count

    def save_inline_row(self, form):
        saved = super().save_inline_row(form)
        self._last_inline_saved = saved.pk
        return saved

    def modal_form_valid(self, form, *, mode):
        user = getattr(self.request, "user", None)
        if mode == "create" and user is not None and getattr(user, "is_authenticated", False):
            form.instance.owner = user
        return super().modal_form_valid(form, mode=mode)


class LivePowerProjectList(PowerProjectList):
    live_queries = True
    live_queries_interval = 0.0


class CustomModalForm(forms.ModelForm):
    class Meta:
        model = GenericProject
        fields = ["name", "status"]

    def clean_name(self):
        val = self.cleaned_data["name"].strip()
        if val.lower() == "forbidden":
            raise forms.ValidationError("Name cannot be forbidden.")
        return val


class ModalFormProjectList(LiveListView):
    model = GenericProject
    list_display = ["name", "status"]
    modal_form_class = CustomModalForm
    modal_mode = "modal"


setattr(sys.modules[MOD], "PowerProjectList", PowerProjectList)
setattr(sys.modules[MOD], "LivePowerProjectList", LivePowerProjectList)
setattr(sys.modules[MOD], "ModalFormProjectList", ModalFormProjectList)

urlpatterns = [
    path("power/", PowerProjectList.as_view(), name="power-list"),
    path("power-live/", LivePowerProjectList.as_view(), name="power-live-list"),
    path("power-modal/", ModalFormProjectList.as_view(), name="power-modal-list"),
]


@pytest.fixture(autouse=True)
def _schema_and_urls():
    if GenericProject._meta.db_table not in connection.introspection.table_names():
        with connection.schema_editor() as editor:
            editor.create_model(GenericProject)
    with override_settings(
        ROOT_URLCONF=MOD,
        LIVEVIEW_ALLOWED_MODULES=[MOD],
        ALLOWED_HOSTS=["*"],
    ):
        yield


def _extract_tab_id(response) -> str:
    match = re.search(r'<meta name="djust-tab" content="([^"]+)"', response.content.decode())
    assert match, "Expected djust-tab meta tag in GET response"
    return match.group(1)


@pytest.fixture
def sample_data():
    User = get_user_model()
    alice = User.objects.create_user(username="alice", password="pw")
    bob = User.objects.create_user(username="bob", password="pw")
    p1 = GenericProject.objects.create(name="alpha", status="open", owner=alice)
    p2 = GenericProject.objects.create(name="beta", status="open", owner=alice)
    p3 = GenericProject.objects.create(name="gamma", status="open", owner=bob)
    p4 = GenericProject.objects.create(name="delta", status="done", owner=alice)
    hidden = GenericProject.objects.create(name="hidden secret", status="open", owner=bob)
    return alice, bob, [p1, p2, p3, p4], hidden


def _mount(view, query="", user=None):
    client = LiveViewTestClient(view, user=user)
    client.mount(query_params=query)
    return client


# ---------------------------------------------------------------------------
# 1. Bulk selection + declarative actions with per-object authorization
# ---------------------------------------------------------------------------


def test_bulk_select_and_action_respects_per_object_authorization(sample_data):
    alice, _bob, [p1, p2, p3, _p4], hidden = sample_data
    client = _mount(PowerProjectList, user=alice)

    html = client.render()
    assert "Mark finished" in html
    assert "Flag urgent" in html
    # Alice lacks auth.delete_group permission, so delete_selected is hidden.
    assert "Delete selected" not in html

    # Attempting to select a row outside get_queryset() is silently ignored.
    client.send_event("toggle_select_row", pk=str(hidden.pk))
    assert client.view_instance.selected_pks == []

    # Select all on page 1 (alpha, beta, delta — sorted by name; gamma is page 2).
    client.send_event("toggle_select_all")
    assert set(client.view_instance.selected_pks) == {str(p1.pk), str(p2.pk), str(_p4.pk)}
    # Toggle select all again deselects the current page.
    client.send_event("toggle_select_all")
    assert client.view_instance.selected_pks == []

    # Mixed selection: Alice's p1 + Bob's p3 (in queryset, fails has_object_permission).
    client.send_event("toggle_select_row", pk=str(p1.pk))
    client.send_event("toggle_select_row", pk=str(p3.pk))
    client.send_event("run_bulk_action", action="mark_done")

    p1.refresh_from_db()
    p3.refresh_from_db()
    assert p1.status == "done"
    assert p3.status == "open"  # Bob's row was NOT mutated
    assert client.view_instance.selected_pks == []
    rendered = client.render()
    assert "Marked 1 finished." in rendered
    assert "1 skipped: permission denied" in rendered


def test_bulk_action_all_unauthorized_raises_permission_denied(sample_data):
    alice, _bob, [_p1, _p2, p3, _p4], _hidden = sample_data
    client = _mount(PowerProjectList, user=alice)

    client.send_event("toggle_select_row", pk=str(p3.pk))
    with pytest.raises(PermissionDenied):
        client.view_instance.run_bulk_action(action="mark_done")

    p3.refresh_from_db()
    assert p3.status == "open"


def test_bulk_action_permission_and_callable_and_unknown_action(sample_data):
    alice, _bob, [p1, p2, _p3, _p4], _hidden = sample_data
    client = _mount(PowerProjectList, user=alice)

    # Action-level permission refusal even if invoked directly.
    client.send_event("toggle_select_row", pk=str(p1.pk))
    with pytest.raises(PermissionDenied):
        client.view_instance.run_bulk_action(action="delete_selected")
    assert GenericProject.objects.filter(pk=p1.pk).exists()

    # Grant permission -> delete_selected succeeds on Alice's own record.
    ct = ContentType.objects.get_for_model(Group)
    perm = Permission.objects.get(content_type=ct, codename="delete_group")
    alice.user_permissions.add(perm)
    alice = get_user_model().objects.get(pk=alice.pk)
    client2 = _mount(PowerProjectList, user=alice)
    assert "Delete selected" in client2.render()
    client2.send_event("toggle_select_row", pk=str(p1.pk))
    client2.send_event("run_bulk_action", action="delete_selected")
    assert not GenericProject.objects.filter(pk=p1.pk).exists()

    # BulkAction wrapper with external callable.
    client2.send_event("toggle_select_row", pk=str(p2.pk))
    client2.send_event("run_bulk_action", action="flag_urgent")
    p2.refresh_from_db()
    assert p2.urgent is True
    assert "Urgent set on 1." in client2.render()

    # Undeclared / arbitrary method name is refused safely.
    client2.send_event("run_bulk_action", action="get_queryset")
    assert "Unknown bulk action." in client2.render()


def _extract_selected_csv(html: str) -> str:
    match = re.search(r'dj-value-selected="([^"]*)"', html)
    assert match is not None, "Expected dj-value-selected attribute in rendered HTML"
    return match.group(1)


def test_bulk_selection_persists_across_http_fallback_posts(sample_data):
    alice, _bob, [p1, p2, _p3, _p4], hidden = sample_data
    browser = Client()
    browser.force_login(alice)
    get_resp = browser.get("/power/")
    assert get_resp.status_code == 200
    tab_headers = {"X-Djust-Tab": _extract_tab_id(get_resp)}
    selected = _extract_selected_csv(get_resp.content.decode())
    assert selected == ""

    r1 = browser.post(
        "/power/",
        data=json.dumps(
            {"event": "toggle_select_row", "params": {"pk": str(p1.pk), "selected": selected}}
        ),
        content_type="application/json",
        headers=tab_headers,
    )
    assert r1.status_code == 200
    html1 = r1.json()["html"]
    assert "1 selected" in html1
    selected = _extract_selected_csv(html1)
    assert selected == str(p1.pk)

    r2 = browser.post(
        "/power/",
        data=json.dumps(
            {"event": "toggle_select_row", "params": {"pk": str(p2.pk), "selected": selected}}
        ),
        content_type="application/json",
        headers=tab_headers,
    )
    assert r2.status_code == 200
    html2 = r2.json()["html"]
    assert "2 selected" in html2
    selected = _extract_selected_csv(html2)
    assert set(selected.split(",")) == {str(p1.pk), str(p2.pk)}

    # Injecting a hidden/out-of-queryset PK via selected is filtered out server-side.
    r3 = browser.post(
        "/power/",
        data=json.dumps(
            {
                "event": "run_bulk_action",
                "params": {"action": "mark_done", "selected": f"{selected},{hidden.pk}"},
            }
        ),
        content_type="application/json",
        headers=tab_headers,
    )
    assert r3.status_code == 200
    p1.refresh_from_db()
    p2.refresh_from_db()
    hidden.refresh_from_db()
    assert (p1.status, p2.status, hidden.status) == ("done", "done", "open")


# ---------------------------------------------------------------------------
# 2. Inline row editing
# ---------------------------------------------------------------------------


def test_inline_row_editing_save_validate_cancel_and_auth(sample_data):
    alice, _bob, [p1, _p2, p3, _p4], hidden = sample_data
    client = _mount(PowerProjectList, user=alice)

    # Start inline edit on Alice's row.
    client.send_event("start_inline_edit", pk=str(p1.pk))
    html = client.render()
    assert 'id="dj-generic-inline-form"' in html
    assert 'name="status"' in html and 'name="urgent"' in html
    # Non-editable columns stay plain text (no name input in inline form).
    assert 'id="dj-generic-inline-%s-name"' % p1.pk not in html

    # Invalid choice keeps row in edit mode with inline error.
    client.send_event("save_inline_edit", pk=str(p1.pk), status="bogus", urgent=True)
    assert client.view_instance.editing_pk == str(p1.pk)
    assert 'role="alert"' in client.render()
    p1.refresh_from_db()
    assert p1.status == "open"

    # Valid save updates only list_editable fields (injected fields ignored).
    client.send_event(
        "save_inline_edit",
        pk=str(p1.pk),
        status="done",
        urgent=True,
        name="hijacked",
        api_token="injected",
    )
    assert client.view_instance.editing_pk == ""
    assert client.view_instance._last_inline_saved == p1.pk
    p1.refresh_from_db()
    assert (p1.name, p1.status, p1.urgent, p1.api_token) == ("alpha", "done", True, "")
    assert "Saved." in client.render()

    # Cancel edit leaves DB unchanged.
    client.send_event("start_inline_edit", pk=str(p1.pk))
    assert client.view_instance.editing_pk == str(p1.pk)
    client.send_event("cancel_inline_edit")
    assert client.view_instance.editing_pk == ""

    # Unauthorized or hidden rows raise PermissionDenied on start and save.
    for forbidden_pk in (str(p3.pk), str(hidden.pk), "999999"):
        with pytest.raises(PermissionDenied):
            client.view_instance.start_inline_edit(pk=forbidden_pk)
        with pytest.raises(PermissionDenied):
            client.view_instance.save_inline_edit(pk=forbidden_pk, status="done", urgent=True)


def test_inline_edit_works_over_http_fallback(sample_data):
    alice, _bob, [p1, _p2, _p3, _p4], _hidden = sample_data
    browser = Client()
    browser.force_login(alice)
    get_resp = browser.get("/power/")
    tab_headers = {"X-Djust-Tab": _extract_tab_id(get_resp)}

    r1 = browser.post(
        "/power/",
        data=json.dumps({"event": "start_inline_edit", "params": {"pk": str(p1.pk)}}),
        content_type="application/json",
        headers=tab_headers,
    )
    assert r1.status_code == 200
    html1 = r1.json()["html"]
    assert "dj-generic-inline-form" in html1
    pk_match = re.search(
        r'<input[^>]*\bname="pk"[^>]*\bvalue="([^"]+)"|<input[^>]*\bvalue="([^"]+)"[^>]*\bname="pk"',
        html1,
    )
    pk_val = (pk_match.group(1) or pk_match.group(2)) if pk_match else ""
    assert pk_val == str(p1.pk)

    r2 = browser.post(
        "/power/",
        data=json.dumps(
            {
                "event": "save_inline_edit",
                "params": {"pk": pk_val, "status": "done", "urgent": True},
            }
        ),
        content_type="application/json",
        headers=tab_headers,
    )
    assert r2.status_code == 200
    p1.refresh_from_db()
    assert (p1.status, p1.urgent) == ("done", True)


# ---------------------------------------------------------------------------
# 3. Modal / drawer create & update with URL sync and live_queries=True
# ---------------------------------------------------------------------------


def test_drawer_create_and_update_url_sync_preserves_list_params(sample_data):
    alice, _bob, [p1, _p2, p3, _p4], hidden = sample_data
    client = _mount(PowerProjectList, query="status=open&page=1", user=alice)

    # Open create drawer: URL keeps status=open and page=1, adds modal=new.
    client.send_event("open_create_modal")
    nav = client.view_instance._pending_navigation[-1]
    assert nav["type"] == "live_patch"
    assert nav["params"] == {"status": "open", "page": "1", "modal": "new"}
    html = client.render()
    assert "dj-generic-dialog--drawer" in html
    assert 'dj-dialog="open"' in html
    assert "New project" in html

    # Validation error keeps drawer open.
    client.send_event("submit_modal", name="", status="open")
    assert 'dj-dialog="open"' in client.render()
    assert 'role="alert"' in client.render()

    # Valid submit creates record with owner stamped, closes drawer, removes modal param.
    client.send_event("submit_modal", name="zeta", status="open", urgent=True, api_token="injected")
    created = GenericProject.objects.get(name="zeta")
    assert (created.owner_id, created.urgent, created.api_token) == (alice.pk, True, "")
    nav_close = client.view_instance._pending_navigation[-1]
    assert nav_close["params"] == {"status": "open", "page": "1"}
    closed_html = client.render()
    assert 'dj-dialog="close"' in closed_html
    assert "Created." in closed_html

    # Open edit drawer on Alice's record.
    client.send_event("open_edit_modal", pk=str(p1.pk))
    assert client.view_instance._pending_navigation[-1]["params"]["modal"] == f"edit:{p1.pk}"
    edit_html = client.render()
    assert 'dj-dialog="open"' in edit_html and 'value="alpha"' in edit_html

    client.send_event("submit_modal", name="alpha updated", status="done", urgent=False)
    p1.refresh_from_db()
    assert (p1.name, p1.status) == ("alpha updated", "done")
    assert 'dj-dialog="close"' in client.render()

    # Direct URL bookmark opens edit drawer; Back (url_change) closes it.
    bookmarked = _mount(PowerProjectList, query=f"status=done&modal=edit:{p1.pk}", user=alice)
    assert 'dj-dialog="open"' in bookmarked.render()
    bookmarked.url_change("status=done")
    assert 'dj-dialog="close"' in bookmarked.render()

    # Unauthorized / hidden record fails closed on event AND direct URL load.
    for forbidden_pk in (str(p3.pk), str(hidden.pk)):
        with pytest.raises(PermissionDenied):
            client.view_instance.open_edit_modal(pk=forbidden_pk)
        direct = _mount(PowerProjectList, query=f"modal=edit:{forbidden_pk}", user=alice)
        direct_html = direct.render()
        assert 'dj-dialog="open"' not in direct_html
        assert "hidden secret" not in direct_html
        assert "Record is not available." in direct_html


def test_custom_modal_form_class_and_modal_mode(sample_data):
    client = _mount(ModalFormProjectList)
    client.send_event("open_create_modal")
    assert "dj-generic-dialog--modal" in client.render()
    client.send_event("submit_modal", name="forbidden", status="open")
    html = client.render()
    assert "Name cannot be forbidden." in html
    assert 'dj-dialog="open"' in html


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_modal_inline_and_bulk_are_live_queries_compatible(sample_data, settings):
    """Two real WS viewers with live_queries=True stay in sync across drawer CRUD,
    inline edits, and bulk actions without closing another viewer's open drawer."""
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": True}
    _live_queries._recent.clear()
    alice, _bob, [p1, _p2, _p3, _p4], _hidden = sample_data
    page_a = await sync_to_async(open_live_page)("/power-live/", user=alice)
    page_b = await sync_to_async(open_live_page)("/power-live/", user=alice)
    live_a = await page_a.connect(timeout=30)
    live_b = await page_b.connect(timeout=30)
    try:
        # Viewer B opens edit drawer on p1 while Viewer A creates a new record.
        open_b = await live_b.send_event("open_edit_modal", {"pk": str(p1.pk)})
        assert "dj-dialog" in json.dumps(open_b)

        await live_a.send_event("open_create_modal")
        await live_a.send_event(
            "submit_modal", {"name": "aaa_realtime", "status": "open", "urgent": True}
        )

        # Viewer B receives live_queries update showing the newly created record
        # (sorts first on page 1) while its own open drawer stays intact.
        push_b = await live_b.receive(("render",), timeout=10)
        push_text = json.dumps(push_b)
        assert "aaa_realtime" in push_text
        assert 'dj-dialog="close"' not in push_text

        # Viewer A edits p1 inline -> Viewer B refreshes automatically.
        await live_a.send_event("start_inline_edit", {"pk": str(p1.pk)})
        await live_a.send_event(
            "save_inline_edit", {"pk": str(p1.pk), "status": "done", "urgent": True}
        )
        push_b2 = await live_b.receive(("render",), timeout=10)
        assert "Finished" in json.dumps(push_b2) or "Yes" in json.dumps(push_b2)
    finally:
        await live_a.close()
        await live_b.close()
        _live_queries._dispatcher.flush()
        _live_queries._registered.clear()


# ---------------------------------------------------------------------------
# 4. Configuration validation & Demo showcase smoke test
# ---------------------------------------------------------------------------


def test_invalid_powerup_declarations_fail_loudly(settings):
    settings.DJUST_SENSITIVE_FIELDS = ["api_token"]
    with pytest.raises(ImproperlyConfigured, match="must be a list"):
        type("BadAct", (LiveListView,), {"actions": "mark_done"})
    with pytest.raises(ImproperlyConfigured, match="must be a list"):
        type("BadEdit", (LiveListView,), {"list_editable": "status"})
    with pytest.raises(ImproperlyConfigured, match="must be a list"):
        type("BadModal", (LiveListView,), {"modal_fields": "name"})
    with pytest.raises(ImproperlyConfigured, match="modal_mode"):
        type("BadMode", (LiveListView,), {"modal_mode": "sheet"})

    for opts, msg in [
        ({"list_display": ["name"], "list_editable": ["status"]}, "not in list_display"),
        ({"list_display": ["name", "api_token"], "list_editable": ["api_token"]}, "sensitive"),
        ({"list_display": ["name"], "modal_fields": ["api_token"]}, "sensitive"),
        ({"list_display": ["name"], "actions": ["no_such_method"]}, "not a method"),
        (
            {"list_display": ["name"], "modal_fields": ["name"], "modal_param": "page"},
            "collides",
        ),
    ]:
        bad = type("BadView", (LiveListView,), {"model": GenericProject, **opts})
        client = _mount(bad)
        with pytest.raises(ImproperlyConfigured, match=msg):
            client.view_instance.get_context_data()


def test_demo_showcase_generic_products_page_renders():
    from demo_app.models import Product
    from djust_demos.views.generic_demo import GenericProductListView

    Product.objects.create(name="Widget", category="Hardware", price="19.99", stock=5)
    with override_settings(ROOT_URLCONF="demo_project.urls"):
        resp = Client().get("/demos/generic/")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Products (djust.generic Showcase)" in html
    assert "Activate selected" in html
    assert "Deactivate selected" in html
    assert "dj-generic-dialog--drawer" in html
    assert GenericProductListView.live_queries is True
