"""Tests for #4520: scoped live_queries, Postgres LISTEN/NOTIFY bridge, and shared @island.

Runs real Django ORM commits, real WebSocket / SSE live sessions, and multi-user
authenticated views to prove:
1. Scoped live_queries wake only matching tenants/scopes across INSERT/UPDATE/DELETE/
   bulk_create/update_fields, and fail closed to table-wide on unscoped/raw/OR writes.
2. Postgres LISTEN/NOTIFY bridge routes external/trigger/CASCADE payloads into live_queries.
3. @island(..., shared=True) renders once for N authenticated viewers while keeping
   personalized outer shells, per-user authorization, tenant isolation, and fail-closed
   private-read detection.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.db.models.signals import pre_delete
from django.template import engines
from django.test import RequestFactory
from django.urls import include, path

from djust import LiveView, event_handler, state
from djust._internal.state import live_queries as _live_queries
from djust._internal.render import shared_render as _shared_render
from djust.db import PostgresNotifyListener, pg_notify_trigger_sql
from djust.islands import island
from djust.sse import sse_urlpatterns
from djust.tenants import TenantInfo
from djust.testing import open_live_page as _open_live_page

pytestmark = [pytest.mark.django_db(transaction=True)]

RENDERS: list = []
ISLAND_LOADS: list = []
ALLOWED_USERS: dict = {}

SCOPED_TPL = (
    "<div dj-root>"
    "<ul>{% for p in perms_list %}<li>{{ p.codename }}:{{ p.name }}</li>{% endfor %}</ul>"
    "</div>"
)

ISLAND_TEMPLATES = {
    "shared_feed.html": (
        "<ul>{% for g in groups %}<li>{{ period }}:{{ g.name }}</li>{% endfor %}</ul>"
    ),
    "shared_scoped.html": (
        "<ul>{% for p in perms_list %}<li>{{ p.codename }}</li>{% endfor %}</ul>"
    ),
    "shared_leaks_user.html": "<p>viewer={{ viewer }}</p>",
    "shared_csrf.html": "<p>tok={{ token }}</p>",
    "shared_mutates.html": "<p>count={{ count }}</p>",
}


class ScopedPermBoard(LiveView):
    """Scoped by ``content_type_id`` (standing in for ``tenant_id`` on a built-in model)."""

    template = SCOPED_TPL
    live_queries = [Permission]
    live_queries_scope = ("content_type_id",)
    live_queries_interval = 0.0
    content_type_id = state(0)

    def mount(self, request, ct_id=0, **kwargs):
        self.content_type_id = int(ct_id)

    def get_context_data(self, **kwargs):
        RENDERS.append(("ScopedPermBoard", self.content_type_id))
        qs = Permission.objects.filter(content_type_id=self.content_type_id).order_by("id")
        return {**super().get_context_data(**kwargs), "perms_list": qs}


class MultiColScopedBoard(LiveView):
    """Scoped by two columns: ``("content_type_id", "codename")``."""

    template = SCOPED_TPL
    live_queries = [Permission]
    live_queries_scope = ("content_type_id", "codename")
    live_queries_interval = 0.0
    content_type_id = state(0)
    codename = state("")

    def mount(self, request, ct_id=0, code="", **kwargs):
        self.content_type_id = int(ct_id)
        self.codename = code

    def get_context_data(self, **kwargs):
        RENDERS.append(("MultiColScopedBoard", self.content_type_id, self.codename))
        qs = Permission.objects.filter(
            content_type_id=self.content_type_id, codename=self.codename
        ).order_by("id")
        return {**super().get_context_data(**kwargs), "perms_list": qs}


class TupleSpecScopedBoard(LiveView):
    """Tuple spec ``[(Model, "col")]``."""

    template = SCOPED_TPL
    live_queries = [Permission]
    live_queries_scope = [(Permission, "content_type_id")]
    live_queries_interval = 0.0
    content_type_id = state(0)

    def mount(self, request, ct_id=0, **kwargs):
        self.content_type_id = int(ct_id)

    def get_context_data(self, **kwargs):
        RENDERS.append(("TupleSpecScopedBoard", self.content_type_id))
        qs = Permission.objects.filter(content_type_id=self.content_type_id).order_by("id")
        return {**super().get_context_data(**kwargs), "perms_list": qs}


class HookScopedBoard(LiveView):
    """Custom ``get_live_queries_scope()`` hook."""

    template = SCOPED_TPL
    live_queries = [Permission]
    live_queries_interval = 0.0
    ct_bucket = state(0)

    def mount(self, request, ct_id=0, **kwargs):
        self.ct_bucket = int(ct_id)

    def get_live_queries_scope(self):
        return {"content_type_id": self.ct_bucket} if self.ct_bucket else None

    def get_context_data(self, **kwargs):
        RENDERS.append(("HookScopedBoard", self.ct_bucket))
        qs = Permission.objects.filter(content_type_id=self.ct_bucket).order_by("id")
        return {**super().get_context_data(**kwargs), "perms_list": qs}


class UnscopedPermBoard(LiveView):
    """Watches ``live_queries = True`` with no scope."""

    template = SCOPED_TPL
    live_queries = True
    live_queries_interval = 0.0

    def get_context_data(self, **kwargs):
        RENDERS.append(("UnscopedPermBoard",))
        return {
            **super().get_context_data(**kwargs),
            "perms_list": Permission.objects.order_by("id"),
        }


class AuthDashboardWithSharedIsland(LiveView):
    """Authenticated outer shell (shows username + CSRF token) with a shared island."""

    login_required = True
    live_queries = [Group]
    live_queries_interval = 0.0
    template = (
        "<div dj-root>"
        "<header>Hello {{ user.username }}</header>"
        "<form>{% csrf_token %}</form>"
        "{{ feed }}"
        "</div>"
    )
    period = state("week")

    def check_permissions(self, request):
        uname = getattr(getattr(request, "user", None), "username", "")
        return ALLOWED_USERS.get(uname, True)

    @island("shared_feed.html", shared=True)
    def feed(self):
        ISLAND_LOADS.append(("feed", self.period))
        return {"period": self.period, "groups": list(Group.objects.order_by("id"))}

    @event_handler()
    def set_period(self, period: str = "month", **kwargs):
        self.period = period

    @event_handler()
    def refresh_feed(self, **kwargs):
        self.feed.refresh()


class AuthScopedSharedIslandBoard(LiveView):
    """Authenticated view combining scoped live_queries + shared @island."""

    login_required = True
    live_queries = [Permission]
    live_queries_scope = ("content_type_id",)
    live_queries_interval = 0.0
    template = "<div dj-root><nav>{{ user.username }}</nav>{{ feed }}</div>"
    content_type_id = state(0)

    def mount(self, request, ct_id=0, **kwargs):
        self.content_type_id = int(ct_id)
        self._tenant = TenantInfo(
            tenant_id=str(self.content_type_id), name=f"t{self.content_type_id}"
        )

    def check_permissions(self, request):
        uname = getattr(getattr(request, "user", None), "username", "")
        return ALLOWED_USERS.get(uname, True)

    @island("shared_scoped.html", shared=True)
    def feed(self):
        ISLAND_LOADS.append(("scoped_feed", self.content_type_id))
        qs = Permission.objects.filter(content_type_id=self.content_type_id).order_by("id")
        return {"perms_list": list(qs)}


class LeakySharedIslandView(LiveView):
    """Misconfigured shared=True island that reads ``self.request.user``."""

    login_required = True
    template = "<div dj-root>{{ box }}</div>"

    @island("shared_leaks_user.html", shared=True)
    def box(self):
        ISLAND_LOADS.append(("leaky", self.request.user.username))
        return {"viewer": self.request.user.username}


class CsrfSharedIslandView(LiveView):
    """Misconfigured shared=True island that emits the request's CSRF token."""

    login_required = True
    template = "<div dj-root>{{ box }}</div>"

    @island("shared_csrf.html", shared=True)
    def box(self):
        from django.middleware.csrf import get_token

        ISLAND_LOADS.append("csrf")
        return {"token": get_token(_shared_render.real_request(self.request))}


class MutatingSharedIslandView(LiveView):
    """Misconfigured shared=True island whose loader mutates the view."""

    login_required = True
    template = "<div dj-root>{{ box }}</div>"

    @island("shared_mutates.html", shared=True)
    def box(self):
        ISLAND_LOADS.append("mutates")
        self._side_effect = getattr(self, "_side_effect", 0) + 1
        return {"count": self._side_effect}


urlpatterns = [
    path("scoped/<int:ct_id>/", ScopedPermBoard.as_view()),
    path("multi/<int:ct_id>/<str:code>/", MultiColScopedBoard.as_view()),
    path("tuple/<int:ct_id>/", TupleSpecScopedBoard.as_view()),
    path("hook/<int:ct_id>/", HookScopedBoard.as_view()),
    path("unscoped/", UnscopedPermBoard.as_view()),
    path("auth-dash/", AuthDashboardWithSharedIsland.as_view()),
    path("auth-scoped/<int:ct_id>/", AuthScopedSharedIslandBoard.as_view()),
    path("leaky/", LeakySharedIslandView.as_view()),
    path("csrf-isl/", CsrfSharedIslandView.as_view()),
    path("mut-isl/", MutatingSharedIslandView.as_view()),
    path("djust/sse/", include(sse_urlpatterns)),
]


def open_live_page(*args, **kwargs):
    """Open a page once the writes made so far are handed on: a test's own setup rows would
    otherwise reach the page as one more render on a slow machine."""
    assert _live_queries._dispatcher.flush()
    return _open_live_page(*args, **kwargs)


@pytest.fixture(autouse=True)
def _env(settings):
    RENDERS.clear()
    ISLAND_LOADS.clear()
    ALLOWED_USERS.clear()
    _shared_render.reset_island_cache_for_tests()
    _live_queries._pg_bridge_started.clear()

    templates = [dict(t) for t in settings.TEMPLATES]
    for tpl in templates:
        if tpl["BACKEND"] == "django.template.backends.django.DjangoTemplates":
            opts = dict(tpl.get("OPTIONS") or {})
            loaders = list(
                opts.get("loaders")
                or [
                    "django.template.loaders.filesystem.Loader",
                    "django.template.loaders.app_directories.Loader",
                ]
            )
            loaders.insert(0, ("django.template.loaders.locmem.Loader", ISLAND_TEMPLATES))
            opts["loaders"] = loaders
            tpl["OPTIONS"] = opts
            tpl["APP_DIRS"] = False
    settings.TEMPLATES = templates
    settings.ROOT_URLCONF = __name__
    settings.DJUST_CONFIG = {"live_queries": True}
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    engines._engines.clear()
    yield
    _shared_render.reset_island_cache_for_tests()
    _live_queries._pg_bridge_started.clear()
    engines._engines.clear()


@pytest.fixture
def content_types():
    ct1 = ContentType.objects.create(app_label="ga6_a", model="itema")
    ct2 = ContentType.objects.create(app_label="ga6_b", model="itemb")
    ct3 = ContentType.objects.create(app_label="ga6_c", model="itemc")
    return ct1, ct2, ct3


async def _no_frame(live, wait: float = 0.2):
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(live.receive(("render",)), timeout=wait)


# ---------------------------------------------------------------------------
# 1. Scoped live_queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scoped_insert_update_delete_and_update_fields_wake_only_matching_tenant(
    content_types,
):
    ct1, ct2, _ct3 = content_types
    p1 = await sync_to_async(open_live_page)(f"/scoped/{ct1.id}/")
    p2 = await sync_to_async(open_live_page)(f"/scoped/{ct2.id}/")

    async with await p1.connect() as live1, await p2.connect() as live2:
        RENDERS.clear()

        # 1. INSERT for ct1 -> wakes live1 only.
        perm = await sync_to_async(Permission.objects.create)(
            content_type=ct1, codename="t1_a", name="Alpha"
        )
        frame = await live1.receive(("render",))
        assert "t1_a:Alpha" in str(frame)
        await _no_frame(live2)
        assert ("ScopedPermBoard", ct2.id) not in RENDERS

        # 2. Full save() for ct1 -> wakes live1 only.
        RENDERS.clear()
        perm.name = "Alpha2"
        await sync_to_async(perm.save)()
        frame = await live1.receive(("render",))
        assert "t1_a:Alpha2" in str(frame)
        await _no_frame(live2)
        assert ("ScopedPermBoard", ct2.id) not in RENDERS

        # 3. save(update_fields=["name"]) (PK-only SQL + pre_save hint) -> wakes live1 only.
        RENDERS.clear()
        perm.name = "Alpha3"
        await sync_to_async(perm.save)(update_fields=["name"])
        frame = await live1.receive(("render",))
        assert "t1_a:Alpha3" in str(frame)
        await _no_frame(live2)
        assert ("ScopedPermBoard", ct2.id) not in RENDERS

        # 4. QuerySet.filter(content_type_id=ct1.id).update(...) -> wakes live1 only.
        RENDERS.clear()
        await sync_to_async(
            lambda: Permission.objects.filter(content_type_id=ct1.id, pk=perm.pk).update(
                name="Alpha4"
            )
        )()
        frame = await live1.receive(("render",))
        assert "t1_a:Alpha4" in str(frame)
        await _no_frame(live2)
        assert ("ScopedPermBoard", ct2.id) not in RENDERS

        # 5. instance.delete() (PK-only SQL + pre_delete hint) -> wakes live1 only.
        RENDERS.clear()
        await sync_to_async(perm.delete)()
        frame = await live1.receive(("render",))
        assert frame is not None
        await _no_frame(live2)
        assert ("ScopedPermBoard", ct2.id) not in RENDERS


@pytest.mark.asyncio
async def test_scoped_cross_tenant_move_and_bulk_create_wake_both_affected_only(content_types):
    ct1, ct2, ct3 = content_types
    perm = await sync_to_async(Permission.objects.create)(
        content_type=ct1, codename="move_me", name="Moved"
    )

    p1 = await sync_to_async(open_live_page)(f"/scoped/{ct1.id}/")
    p2 = await sync_to_async(open_live_page)(f"/scoped/{ct2.id}/")
    p3 = await sync_to_async(open_live_page)(f"/scoped/{ct3.id}/")

    async with (
        await p1.connect() as live1,
        await p2.connect() as live2,
        await p3.connect() as live3,
    ):
        RENDERS.clear()

        # Move row from ct1 -> ct2: WHERE has ct1, SET has ct2 -> both live1 & live2 wake, NOT live3.
        await sync_to_async(
            lambda: Permission.objects.filter(content_type_id=ct1.id, pk=perm.pk).update(
                content_type_id=ct2.id
            )
        )()
        await live1.receive(("render",))
        frame2 = await live2.receive(("render",))
        assert "move_me:Moved" in str(frame2)
        await _no_frame(live3)
        assert ("ScopedPermBoard", ct3.id) not in RENDERS

        # bulk_create touching ct1 and ct2 -> live1 & live2 wake, NOT live3.
        RENDERS.clear()
        await sync_to_async(Permission.objects.bulk_create)(
            [
                Permission(content_type=ct1, codename="bulk1", name="B1"),
                Permission(content_type=ct2, codename="bulk2", name="B2"),
            ]
        )
        f1 = await live1.receive(("render",))
        f2 = await live2.receive(("render",))
        assert "bulk1:B1" in str(f1)
        assert "bulk2:B2" in str(f2)
        await _no_frame(live3)
        assert ("ScopedPermBoard", ct3.id) not in RENDERS


@pytest.mark.asyncio
async def test_unscoped_bulk_and_or_raw_sql_fail_closed_to_all_tenants(content_types):
    ct1, ct2, _ct3 = content_types
    await sync_to_async(Permission.objects.create)(content_type=ct1, codename="u1", name="One")
    await sync_to_async(Permission.objects.create)(content_type=ct2, codename="u2", name="Two")

    p1 = await sync_to_async(open_live_page)(f"/scoped/{ct1.id}/")
    p2 = await sync_to_async(open_live_page)(f"/scoped/{ct2.id}/")

    async with await p1.connect() as live1, await p2.connect() as live2:
        RENDERS.clear()

        # Unscoped bulk UPDATE (no content_type_id in WHERE) -> wakes BOTH tenants.
        await sync_to_async(lambda: Permission.objects.filter(name="One").update(name="OneBulk"))()
        await live1.receive(("render",))
        await live2.receive(("render",))

        # Raw SQL with top-level OR -> must fail closed and wake BOTH tenants.
        RENDERS.clear()

        def _raw_or_update():
            with connection.cursor() as cur:
                cur.execute(
                    'UPDATE "auth_permission" SET "name" = %s '
                    'WHERE "content_type_id" = %s OR "codename" = %s',
                    ["OrUpdated", ct1.id, "u2"],
                )

        await sync_to_async(_raw_or_update)()
        f1 = await live1.receive(("render",))
        f2 = await live2.receive(("render",))
        assert "OrUpdated" in str(f1)
        assert "OrUpdated" in str(f2)


@pytest.mark.asyncio
async def test_multi_column_tuple_spec_and_hook_scopes(content_types):
    ct1, ct2, _ct3 = content_types
    pm1 = await sync_to_async(open_live_page)(f"/multi/{ct1.id}/alpha/")
    pm2 = await sync_to_async(open_live_page)(f"/multi/{ct1.id}/beta/")
    pt = await sync_to_async(open_live_page)(f"/tuple/{ct1.id}/")
    ph = await sync_to_async(open_live_page)(f"/hook/{ct2.id}/")

    async with (
        await pm1.connect() as m1,
        await pm2.connect() as m2,
        await pt.connect() as tup,
        await ph.connect() as hook,
    ):
        RENDERS.clear()

        # INSERT (ct1, "alpha") -> wakes m1 and tup, NOT m2 (wrong codename) and NOT hook (ct2).
        await sync_to_async(Permission.objects.create)(content_type=ct1, codename="alpha", name="A")
        await m1.receive(("render",))
        await tup.receive(("render",))
        await _no_frame(m2)
        await _no_frame(hook)

        # Partial write constraining only content_type_id=ct1 (no codename in WHERE) ->
        # wakes BOTH m1 and m2 (fail-closed on missing col) and tup, still NOT hook (ct2).
        RENDERS.clear()
        await sync_to_async(
            lambda: Permission.objects.filter(content_type_id=ct1.id).update(name="Partial")
        )()
        await m1.receive(("render",))
        await m2.receive(("render",))
        await tup.receive(("render",))
        await _no_frame(hook)


@pytest.mark.asyncio
async def test_wire_message_carries_only_opaque_hashes_and_notify_helper_works(content_types):
    ct1, ct2, _ct3 = content_types
    sent: list = []

    class _FakeLayer:
        async def group_send(self, group, message):
            sent.append((group, message))

        async def new_channel(self):
            return "ch"

        async def group_add(self, group, channel):
            pass

        async def receive(self, channel):
            await asyncio.sleep(10)

    p1 = await sync_to_async(open_live_page)(f"/scoped/{ct1.id}/")
    p2 = await sync_to_async(open_live_page)(f"/scoped/{ct2.id}/")

    async with await p1.connect() as live1, await p2.connect() as live2:
        orig_layer = _live_queries._shared_layer
        _live_queries._shared_layer = lambda: _FakeLayer()
        try:
            _live_queries.notify(Permission, scopes={"content_type_id": ct1.id})
            await sync_to_async(_live_queries._dispatcher.flush)()
            await live1.receive(("render",))
            await _no_frame(live2)
        finally:
            _live_queries._shared_layer = orig_layer

        assert sent, "expected wire message to shared layer"
        _group, msg = sent[-1]
        raw_wire = json.dumps(msg)
        expected_hash = _live_queries.scope_hash("content_type_id", ct1.id)
        assert expected_hash in raw_wire
        # Raw tenant/content_type value must not appear verbatim in scope payload.
        assert msg["scopes"] == {"auth_permission": {"content_type_id": [expected_hash]}}

        # Cross-process receive_message with foreign process token wakes ONLY ct2.
        h2 = _live_queries.scope_hash("content_type_id", ct2.id)
        _live_queries.receive_message(
            {
                "type": "djust.live",
                "process": "other-worker-process",
                "tables": ["auth_permission"],
                "unknown": False,
                "scopes": {"auth_permission": {"content_type_id": [h2]}},
            }
        )
        await live2.receive(("render",))
        await _no_frame(live1)

        # Backwards-compat: message with NO "scopes" key wakes BOTH views.
        _live_queries.receive_message(
            {
                "type": "djust.live",
                "process": "legacy-worker-process",
                "tables": ["auth_permission"],
                "unknown": False,
            }
        )
        await live1.receive(("render",))
        await live2.receive(("render",))


def test_unscoped_models_keep_no_pre_delete_signal_listeners():
    """Connecting scoped signals for ``content_type_id`` must NOT attach listeners to ``Group``."""
    _live_queries._ensure_scope_signals(frozenset({"content_type_id"}))
    assert pre_delete.has_listeners(Permission)
    assert not pre_delete.has_listeners(Group)


def test_tenant_mixin_attribute_auto_resolves_tenant_id_scope():
    class _TenantView(LiveView):
        live_queries = [Group]
        live_queries_scope = ("tenant_id",)

    v = _TenantView()
    v._tenant = TenantInfo(tenant_id="acme", name="Acme")
    scopes = _live_queries.live_scopes(v)
    assert scopes == {
        None: {"tenant_id": frozenset({_live_queries.scope_hash("tenant_id", "acme")})}
    }


# ---------------------------------------------------------------------------
# 2. Postgres LISTEN/NOTIFY bridge into live_queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pg_notify_bridge_dispatches_scoped_and_mapped_table_refreshes(
    settings, content_types, monkeypatch
):
    ct1, ct2, _ct3 = content_types
    settings.DJUST_CONFIG = {
        "live_queries": True,
        "live_queries_pg_notify": {
            "djust_live_queries": None,
            "perm_changes": Permission,
        },
    }

    p1 = await sync_to_async(open_live_page)(f"/scoped/{ct1.id}/")
    p2 = await sync_to_async(open_live_page)(f"/scoped/{ct2.id}/")
    pu = await sync_to_async(open_live_page)("/unscoped/")

    # Even with channel_layer=None, PostgresNotifyListener._dispatch bridges into live_queries.
    monkeypatch.setattr("channels.layers.get_channel_layer", lambda: None)
    listener = PostgresNotifyListener()

    async with (
        await p1.connect() as live1,
        await p2.connect() as live2,
        await pu.connect() as live_u,
    ):
        RENDERS.clear()

        # Scoped JSON payload from a Postgres trigger -> wakes ct1 + unscoped, NOT ct2.
        await listener._dispatch(
            "djust_live_queries",
            json.dumps({"table": "auth_permission", "scope": {"content_type_id": ct1.id}}),
        )
        await live1.receive(("render",))
        await live_u.receive(("render",))
        await _no_frame(live2)

        # Empty payload on channel mapped to Permission -> wakes all views watching Permission.
        await listener._dispatch("perm_changes", "")
        await live1.receive(("render",))
        await live2.receive(("render",))
        await live_u.receive(("render",))

        # Plain table-name text payload -> wakes all views watching auth_permission.
        await listener._dispatch("djust_live_queries", "auth_permission")
        await live1.receive(("render",))
        await live2.receive(("render",))
        await live_u.receive(("render",))

        # Unknown/malformed payload -> wakes live_queries=True (live_u), ignored by named-table views.
        await listener._dispatch("djust_live_queries", "not valid table name!")
        await live_u.receive(("render",))
        await _no_frame(live1)
        await _no_frame(live2)


def test_pg_notify_trigger_sql_generation_and_validation():
    sql = pg_notify_trigger_sql(
        Permission,
        channel="djust_live_queries",
        scope_columns=("content_type_id",),
    )
    assert 'CREATE OR REPLACE FUNCTION "djust_notify_auth_permission"()' in sql
    assert 'AFTER INSERT OR UPDATE OR DELETE ON "auth_permission"' in sql
    assert "PERFORM pg_notify('djust_live_queries', payload);" in sql
    assert 'NEW."content_type_id"' in sql
    assert 'OLD."content_type_id"' in sql
    assert 'json_build_array(OLD."content_type_id", NEW."content_type_id")' in sql

    unscoped_sql = pg_notify_trigger_sql("shop_order", channel="orders_ch")
    assert "scope_obj" not in unscoped_sql
    assert "PERFORM pg_notify('orders_ch', payload);" in unscoped_sql

    with pytest.raises(ValueError):
        pg_notify_trigger_sql("bad; DROP TABLE users", channel="djust_live_queries")
    with pytest.raises(ValueError):
        pg_notify_trigger_sql(Permission, scope_columns=("bad col",))
    with pytest.raises(ValueError):
        pg_notify_trigger_sql(Permission, channel="bad-channel!")


# ---------------------------------------------------------------------------
# 3. Shared islands (@island(..., shared=True))
# ---------------------------------------------------------------------------


def test_island_shared_validation():
    with pytest.raises(TypeError, match="bool"):

        class _Bad(LiveView):
            @island("shared_feed.html", shared="yes")  # type: ignore[arg-type]
            def box(self):
                return {}


@pytest.mark.asyncio
async def test_shared_island_renders_once_for_authenticated_viewers_and_enforces_auth():
    alice = await sync_to_async(User.objects.create_user)("alice", password="pw")
    bob = await sync_to_async(User.objects.create_user)("bob", password="pw")
    await sync_to_async(Group.objects.create)(name="g1")

    p_alice = await sync_to_async(open_live_page)("/auth-dash/", user=alice)
    p_bob = await sync_to_async(open_live_page)("/auth-dash/", user=bob)

    # Outer shell is personalized per user with their own username and CSRF token,
    # while the shared island rendered ONCE across both initial mounts.
    assert "Hello alice" in p_alice.html
    assert "Hello bob" in p_bob.html
    assert "week:g1" in p_alice.html
    assert "week:g1" in p_bob.html
    assert len(ISLAND_LOADS) == 1

    async with await p_alice.connect() as live_a, await p_bob.connect() as live_b:
        ISLAND_LOADS.clear()

        # DB write triggers live_queries refresh for both authenticated viewers;
        # the shared island renders ONCE for both.
        await sync_to_async(Group.objects.create)(name="g2")
        fa = await live_a.receive(("render",))
        fb = await live_b.receive(("render",))
        assert "week:g2" in str(fa)
        assert "week:g2" in str(fb)
        assert len(ISLAND_LOADS) == 1

        # Different island input (bob switches period to "month") renders separately.
        ISLAND_LOADS.clear()
        fb = await live_b.send_event("set_period", {"period": "month"})
        assert "month:g2" in str(fb)
        assert ISLAND_LOADS == [("feed", "month")]

        # Explicit refresh() never returns a pre-refresh cached offer.
        ISLAND_LOADS.clear()
        await live_a.send_event("refresh_feed")
        assert ISLAND_LOADS == [("feed", "week")]

        # Revoke bob's permission -> bob is blocked while alice still gets updates.
        ALLOWED_USERS["bob"] = False
        ISLAND_LOADS.clear()
        await sync_to_async(Group.objects.create)(name="g3")
        fa = await live_a.receive(("render",))
        assert "week:g3" in str(fa)
        # Bob's refresh is denied by check_permissions -> server closes socket with 4403.
        with pytest.raises(AssertionError, match="4403"):
            await live_b.receive(("render",))


@pytest.mark.asyncio
async def test_shared_island_combined_with_scoped_live_queries_isolates_tenants(content_types):
    ct1, ct2, _ct3 = content_types
    alice = await sync_to_async(User.objects.create_user)("alice_t1", password="pw")
    bob = await sync_to_async(User.objects.create_user)("bob_t1", password="pw")
    carol = await sync_to_async(User.objects.create_user)("carol_t2", password="pw")
    await sync_to_async(Permission.objects.create)(content_type=ct1, codename="init_t1", name="I1")
    await sync_to_async(Permission.objects.create)(content_type=ct2, codename="init_t2", name="I2")

    pa = await sync_to_async(open_live_page)(f"/auth-scoped/{ct1.id}/", user=alice)
    pb = await sync_to_async(open_live_page)(f"/auth-scoped/{ct1.id}/", user=bob)
    pc = await sync_to_async(open_live_page)(f"/auth-scoped/{ct2.id}/", user=carol)

    # Alice and Bob (same tenant) shared 1 island load; Carol (other tenant) ran her own.
    assert "init_t1" in pa.html and "init_t1" in pb.html and "init_t2" not in pa.html
    assert "init_t2" in pc.html and "init_t1" not in pc.html
    assert ISLAND_LOADS == [("scoped_feed", ct1.id), ("scoped_feed", ct2.id)]

    async with (
        await pa.connect() as live_a,
        await pb.connect() as live_b,
        await pc.connect() as live_c,
    ):
        ISLAND_LOADS.clear()

        # Write for ct1: Alice and Bob BOTH update with ONE shared island render; Carol stays idle!
        await sync_to_async(Permission.objects.create)(
            content_type=ct1, codename="new_t1", name="N1"
        )
        fa = await live_a.receive(("render",))
        fb = await live_b.receive(("render",))
        assert "new_t1" in str(fa)
        assert "new_t1" in str(fb)
        await _no_frame(live_c)
        assert ISLAND_LOADS == [("scoped_feed", ct1.id)]


@pytest.mark.asyncio
async def test_shared_island_invalidates_immediately_on_write_even_with_live_queries_off(settings):
    settings.DJUST_CONFIG = {"live_queries": False}
    alice = await sync_to_async(User.objects.create_user)("alice_nolq", password="pw")
    bob = await sync_to_async(User.objects.create_user)("bob_nolq", password="pw")
    await sync_to_async(Group.objects.create)(name="before")

    p1 = await sync_to_async(open_live_page)("/auth-dash/", user=alice)
    assert "week:before" in p1.html
    assert len(ISLAND_LOADS) == 1

    # Write outside any LiveView while live_queries=False: shared island offer must invalidate.
    await sync_to_async(Group.objects.create)(name="after")
    p2 = await sync_to_async(open_live_page)("/auth-dash/", user=bob)
    assert "week:after" in p2.html
    assert len(ISLAND_LOADS) == 2


@pytest.mark.asyncio
async def test_shared_island_refuses_private_reads_csrf_and_mutations(caplog):
    alice = await sync_to_async(User.objects.create_user)("alice_priv", password="pw")
    bob = await sync_to_async(User.objects.create_user)("bob_priv", password="pw")

    # 1. Reading request.user -> refuses sharing, warns once, each user sees their own name.
    with caplog.at_level("WARNING", logger="djust._internal.render.shared_render"):
        pa = await sync_to_async(open_live_page)("/leaky/", user=alice)
        pb = await sync_to_async(open_live_page)("/leaky/", user=bob)
    assert "viewer=alice_priv" in pa.html
    assert "viewer=bob_priv" in pb.html
    assert "viewer=alice_priv" not in pb.html
    assert any("reads request.user" in rec.message for rec in caplog.records)

    # 2. Emitting CSRF token -> refuses sharing, each user gets their own token.
    caplog.clear()
    with caplog.at_level("WARNING", logger="djust._internal.render.shared_render"):
        ca = await sync_to_async(open_live_page)("/csrf-isl/", user=alice)
        cb = await sync_to_async(open_live_page)("/csrf-isl/", user=bob)
    assert ca.html != cb.html
    assert any("CSRF token" in rec.message for rec in caplog.records)

    # 3. Mutating view state -> refuses sharing.
    caplog.clear()
    with caplog.at_level("WARNING", logger="djust._internal.render.shared_render"):
        await sync_to_async(open_live_page)("/mut-isl/", user=alice)
        await sync_to_async(open_live_page)("/mut-isl/", user=bob)
    assert ISLAND_LOADS.count("mutates") == 2
    assert any("changes the view" in rec.message for rec in caplog.records)


def test_shared_island_does_not_publish_uncommitted_atomic_reads():
    """An island rendered inside an uncommitted transaction.atomic() is never shared."""
    alice = User.objects.create_user("alice_tx", password="pw")
    bob = User.objects.create_user("bob_tx", password="pw")
    rf = RequestFactory()

    req_a = rf.get("/auth-dash/")
    req_a.user = alice
    view_a = AuthDashboardWithSharedIsland()
    view_a.request = req_a

    with transaction.atomic():
        Group.objects.create(name="uncommitted_secret")
        html_a = str(view_a.feed.render())
        assert "uncommitted_secret" in html_a
        transaction.set_rollback(True)

    # Rolled back: Bob must NOT receive Alice's uncommitted row from the shared cache.
    req_b = rf.get("/auth-dash/")
    req_b.user = bob
    view_b = AuthDashboardWithSharedIsland()
    view_b.request = req_b
    html_b = str(view_b.feed.render())
    assert "uncommitted_secret" not in html_b
