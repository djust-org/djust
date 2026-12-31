"""Cases the first version of #4520 got wrong.

1. ``@island(shared=True)`` showed one viewer the island of another when its loader read the
   view through ``self.kwargs``, a helper function or ``page_title``: only names found in the
   loader's own code were compared.
2. A scoped page missed writes: a UUID scope never matched on SQLite, and a row that
   ``save()`` moved to another scope stayed on the page it left.
"""

from __future__ import annotations

import asyncio
import enum
import uuid

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Permission, User
from django.db import connection, models, transaction
from django.test import Client
from django.urls import path

from djust import LiveView, state
from djust._internal.state import live_queries as _live_queries
from djust._internal.render import shared_render as _shared_render
from djust.islands import island
from djust.testing import open_live_page
from djust.tests import test_live_queries_ga6_4520 as base
from djust.tests.test_live_queries_ga6_4520 import _env, content_types  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True)]

BOX = "<div dj-root>{{ box }}</div>"
LOADS: list = []


class PrefixedField(models.IntegerField):
    """``"org_7"`` in Python, ``7`` in the database."""

    def get_prep_value(self, value):
        return int(str(value).removeprefix("org_"))

    def from_db_value(self, value, expression, connection):
        return "org_%s" % value


class ScopeRow(models.Model):
    tenant_id = models.UUIDField()
    org_id = PrefixedField(default="org_1")
    name = models.CharField(max_length=20)

    class Meta:
        # Not "djust": live queries ignore the framework's own tables.
        app_label = "auth"
        db_table = "scope_row_4538"


class _RowBoard(LiveView):
    template = "<div dj-root>{% for o in rows %}<p>{{ o.name }}</p>{% endfor %}</div>"
    live_queries = [ScopeRow]
    live_queries_interval = 0.0


class UuidBoard(_RowBoard):
    live_queries_scope = ("tenant_id",)
    tenant_id = state("")

    def mount(self, request, tid=None, **kwargs):
        self.tenant_id = str(tid)

    def get_context_data(self, **kwargs):
        rows = ScopeRow.objects.filter(tenant_id=self.tenant_id).order_by("id")
        return super().get_context_data(rows=list(rows.values("name")), **kwargs)


class OrgBoard(_RowBoard):
    live_queries_scope = ("org_id",)
    org_id = state("")

    def mount(self, request, org=None, **kwargs):
        self.org_id = org

    def get_context_data(self, **kwargs):
        rows = ScopeRow.objects.filter(org_id=self.org_id).order_by("id")
        return super().get_context_data(rows=list(rows.values("name")), **kwargs)


class KwargsIsland(LiveView):
    template = BOX
    login_required = True

    @island("shared_4538.html", shared=True)
    def box(self):
        LOADS.append("kwargs")
        perms = Permission.objects.filter(content_type_id=self.kwargs["ct_id"])
        return {"v": ",".join(perms.values_list("codename", flat=True))}


def _load_for(view):
    return "private-%s" % view.owner_id


class HelperIsland(LiveView):
    template = BOX
    login_required = True

    def mount(self, request, **kwargs):
        self.owner_id = request.user.id

    @island("shared_4538.html", shared=True)
    def box(self):
        return {"v": _load_for(self)}


class TitleIsland(LiveView):
    template = BOX
    login_required = True

    def mount(self, request, **kwargs):
        self.page_title = "private-%s" % request.user.id

    @island("shared_4538.html", shared=True)
    def box(self):
        return {"v": self.page_title}


class NestedIsland(LiveView):
    template = "<div dj-root>{{ mine }}{{ box }}</div>"
    login_required = True

    @island("shared_4538.html")
    def mine(self):
        return {"v": "private-%s" % self.request.user.id}

    @island("shared_4538.html", shared=True)
    def box(self):
        return {"v": "copy of %s" % self.mine}


urlpatterns = [
    *base.urlpatterns,
    path("uuid/<uuid:tid>/", UuidBoard.as_view()),
    path("org/<str:org>/", OrgBoard.as_view()),
    path("kwargs/<int:ct_id>/", KwargsIsland.as_view()),
    path("helper/", HelperIsland.as_view()),
    path("title/", TitleIsland.as_view()),
    path("nested/", NestedIsland.as_view()),
]


@pytest.fixture(autouse=True)
def _pages(_env, settings, monkeypatch):  # noqa: F811
    settings.ROOT_URLCONF = __name__
    settings.LIVEVIEW_ALLOWED_MODULES = [base.__name__, __name__]
    monkeypatch.setitem(base.ISLAND_TEMPLATES, "shared_4538.html", "<b>{{ v }}</b>")
    LOADS.clear()


@pytest.fixture
def rows_table():
    with connection.schema_editor() as editor:
        editor.create_model(ScopeRow)
    yield
    with connection.schema_editor() as editor:
        editor.delete_model(ScopeRow)


async def _update(live, wait=2.0):
    try:
        return await asyncio.wait_for(live.receive(("render",)), timeout=wait)
    except asyncio.TimeoutError:
        return None


def _html_for(username, url):
    client = Client()
    user, _made = User.objects.get_or_create(username=username)
    client.force_login(user)
    return client.get(url).content.decode(), user


# -- shared islands ---------------------------------------------------------


def test_url_arguments_keep_islands_apart(content_types):  # noqa: F811
    a, b, _ = content_types
    for ct, name in ((a, "secret_a"), (b, "secret_b")):
        Permission.objects.create(content_type=ct, codename=name, name=name)
    # Writes are announced in batches that carry the time of their last write. On a slow
    # machine these rows and the first viewer's login shared one, and the island they had
    # already loaded looked older than its table, so it was loaded once more.
    assert _live_queries._dispatcher.flush()
    first, _user = _html_for("u1", f"/kwargs/{a.id}/")
    second, _user = _html_for("u2", f"/kwargs/{b.id}/")
    assert "secret_a" in first
    assert "secret_b" in second and "secret_a" not in second
    # Two viewers of the same address still share it.
    assert "secret_a" in _html_for("u3", f"/kwargs/{a.id}/")[0]
    assert len(LOADS) == 2


@pytest.mark.parametrize("url", ["/helper/", "/title/", "/nested/"])
def test_what_a_loader_reaches_indirectly_is_not_shared(url):
    first, one = _html_for("u1", url)
    second, two = _html_for("u2", url)
    assert f"private-{one.id}<" in first
    assert f"private-{two.id}<" in second and f"private-{one.id}<" not in second


# -- scoped live queries ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_uuid_scope_sees_its_own_inserts(rows_table):
    mine, other = uuid.uuid4(), uuid.uuid4()
    page = await sync_to_async(open_live_page)(f"/uuid/{mine}/")
    async with await page.connect() as live:
        await sync_to_async(ScopeRow.objects.create)(tenant_id=other, name="theirs")
        assert await _update(live, 0.7) is None
        await sync_to_async(ScopeRow.objects.create)(tenant_id=mine, name="hello")
        assert "hello" in str(await _update(live))


@pytest.mark.asyncio
async def test_a_column_with_its_own_conversion_is_not_scoped(rows_table):
    page = await sync_to_async(open_live_page)("/org/org_7/")
    async with await page.connect() as live:
        await sync_to_async(ScopeRow.objects.create)(
            tenant_id=uuid.uuid4(), org_id="org_7", name="hello"
        )
        assert "hello" in str(await _update(live))


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [None, ["content_type"]])
async def test_a_row_moved_by_save_leaves_its_old_page(content_types, fields):  # noqa: F811
    a, b, _ = content_types
    perm = await sync_to_async(Permission.objects.create)(content_type=a, codename="mv", name="mv")
    page_a = await sync_to_async(open_live_page)(f"/scoped/{a.id}/")
    page_b = await sync_to_async(open_live_page)(f"/scoped/{b.id}/")
    async with await page_a.connect() as live_a, await page_b.connect() as live_b:

        def move():
            row = Permission.objects.get(pk=perm.pk)
            row.content_type_id = b.id
            row.save(update_fields=fields)

        await sync_to_async(move)()
        assert await _update(live_b), "the page it joined"
        assert await _update(live_a), "the page it left"


class _Scopes:
    """The scopes noted for the writes of a block; ``{}`` is a table-wide one."""

    def __init__(self, monkeypatch):
        self.seen = []
        real = _live_queries._extract_write_scopes

        def spy(*args):
            found = real(*args)
            self.seen.append(found)
            return found

        monkeypatch.setattr(_live_queries, "_extract_write_scopes", spy)

    def of(self, write):
        self.seen.clear()
        write()
        return self.seen[-1]


@pytest.fixture
def scopes(monkeypatch):
    columns = frozenset({"content_type_id"})
    monkeypatch.setattr(_live_queries, "_seen_scope_cols", set(columns))
    _live_queries._ensure_scope_signals(columns, [Permission])
    return _Scopes(monkeypatch)


def test_an_unmoved_row_stays_scoped_and_an_unknown_one_does_not(scopes, content_types):  # noqa: F811
    a, b, _ = content_types
    in_a = {
        "auth_permission": {"content_type_id": {_live_queries.scope_hash("content_type_id", a.id)}}
    }
    pk = Permission.objects.create(content_type=a, codename="x", name="x").pk
    row = Permission.objects.get(pk=pk)
    assert scopes.of(row.save) == in_a
    # Its new scope is in memory only: the row that is written is still in ``a``.
    row.content_type_id = b.id
    assert scopes.of(lambda: row.save(update_fields=["name"])) == {}
    # An instance that was never read says nothing about where the row was.
    blind = Permission(pk=pk, content_type=b, codename="x", name="x")
    assert scopes.of(lambda: blind.save(force_update=True)) == {}
    # Saved in ``b`` now, and known to be.
    assert scopes.of(blind.save) != {}


def test_a_move_that_was_rolled_back_is_not_trusted(scopes, content_types):  # noqa: F811
    a, b, _ = content_types
    pk = Permission.objects.create(content_type=a, codename="x", name="x").pk
    row = Permission.objects.get(pk=pk)
    row.content_type_id = b.id
    with pytest.raises(RuntimeError), transaction.atomic():
        row.save()
        raise RuntimeError
    assert scopes.of(row.save) == {}


class _Region(str, enum.Enum):
    EU = "eu"


@pytest.mark.parametrize(
    "view_value, statement_value",
    [
        (uuid.UUID(int=7), uuid.UUID(int=7).hex),
        (str(uuid.UUID(int=7)).upper(), uuid.UUID(int=7)),
        (True, 1),
        (7, "7"),
        ("007", 7),
        (_Region.EU, "eu"),
        ("Acme", "acme"),
    ],
)
def test_values_a_database_takes_for_equal_share_a_scope(view_value, statement_value):
    assert _live_queries.scope_hash("c", view_value) == _live_queries.scope_hash(
        "c", statement_value
    )


def test_shared_island_state_does_not_depend_on_djangos_head_alias(content_types):  # noqa: F811
    _shared_render.reset_island_cache_for_tests()
    a, _b, _ = content_types
    _html_for("u1", f"/kwargs/{a.id}/")
    assert not _shared_render._island_said
