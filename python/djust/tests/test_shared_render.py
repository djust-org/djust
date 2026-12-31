"""Shared render: viewers who see the same page share one render, and only those.

The pages are opened over real sockets, each by its own logged-in user, and pushed
to with ``push_to_view``. What a viewer must never get is another viewer's page.
"""

from __future__ import annotations

import copy
import json
import time

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Group, User
from django.template import engines
from django.urls import include, path
from django.utils import timezone

from djust import LiveView, event_handler, sse, state
from djust._internal.state import live_queries as _live_queries
from djust._internal.render import shared_render as _shared_render
from djust.decorators import push_handler
from djust.islands import island
from djust.live_tasks import LiveTaskMixin
from djust.models import LiveTaskRun
from djust.push import apush_to_view
from djust.sse import sse_urlpatterns
from djust.tenants import TenantInfo, TenantMixin, get_current_tenant
from djust.testing import open_live_page

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]

RENDERS: list = []
VIEWS: list = []

LIST = "<ul>{% for g in groups %}<li>{{ g.name }}</li>{% endfor %}</ul>"


class _Base(LiveView):
    shared_render = True
    template = "<div dj-root>" + LIST + "<b>{{ n }}</b></div>"
    n = state(0)

    def mount(self, request, **kwargs):
        VIEWS.append(self)

    def get_context_data(self, **kwargs):
        RENDERS.append(self)
        return super().get_context_data(groups=Group.objects.order_by("id"), **kwargs)

    @push_handler
    def refresh(self, **kwargs):
        self.set_changed_keys("groups")

    @event_handler()
    def bump(self, **kwargs):
        self.n += 1


class Shared(_Base):
    live_queries = True
    live_queries_interval = 0.0


class ReadsUserInCode(_Base):
    template = "<div dj-root><i>{{ me }}</i>" + LIST + "</div>"

    def get_context_data(self, **kwargs):
        return super().get_context_data(me=self.request.user.username, **kwargs)


class ReadsSessionInCode(_Base):
    template = "<div dj-root><i>{{ me }}</i>" + LIST + "</div>"

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            "me": User.objects.get(pk=self.request.session["_auth_user_id"]).username,
        }


class ReadsRequestDict(_Base):
    """``vars()`` is a way around ``request.user`` that the recorder must see too."""

    template = "<div dj-root><i>{{ me }}</i>" + LIST + "</div>"

    def get_context_data(self, **kwargs):
        user = vars(self.request).get("user") or self.request.user
        return super().get_context_data(me=user.username, **kwargs)


class ReadsUserInTemplate(_Base):
    """The part that names the user is not rendered again when the list changes."""

    template = "<div dj-root><i>{{ user.username }}</i>" + LIST + "</div>"


class ReadsUserInRow(_Base):
    """Nothing private is on the page until there is a row."""

    template = (
        "<div dj-root><ul>{% for g in groups %}<li>{{ g.name }} for {{ user.username }}</li>"
        "{% endfor %}</ul></div>"
    )


class BranchesOnUser(_Base):
    template = (
        "<div dj-root><ul>{% for g in groups %}<li>{{ g.name }}"
        "{% if user.username == 'root' %} root-only{% endif %}</li>{% endfor %}</ul></div>"
    )


class ReadsPerms(_Base):
    template = (
        "<div dj-root>{% if perms.auth.add_group %}<i>may-add</i>{% endif %}" + LIST + "</div>"
    )


class ReadsRequest(_Base):
    template = "<div dj-root><i>{{ request.user.username }}</i>" + LIST + "</div>"


class HasCsrf(_Base):
    template = "<div dj-root><form>{% csrf_token %}</form>" + LIST + "</div>"


class ReadsProcessor(_Base):
    template = "<div dj-root><i>{{ inbox }}</i>" + LIST + "</div>"


class CopiesUser(_Base):
    template = "<div dj-root><i>{{ me }}</i>" + LIST + "</div>"
    me = state("")

    def mount(self, request, **kwargs):
        super().mount(request, **kwargs)
        self.me = request.user.username


class ChangesItself(_Base):
    template = "<div dj-root>" + LIST + "<i>{{ seen }}</i></div>"

    def mount(self, request, **kwargs):
        super().mount(request, **kwargs)
        self._seen = 0

    def get_context_data(self, **kwargs):
        self._seen += 1
        return super().get_context_data(seen=self._seen, **kwargs)


class PublicRequest(_Base):
    """Reads only the address, which viewers who share have in common."""

    template = "<div dj-root><i>{{ where }}</i>" + LIST + "</div>"

    def get_context_data(self, **kwargs):
        return super().get_context_data(where=self.request.path, **kwargs)


class ShowsTasks(LiveTaskMixin, _Base):
    template = (
        "<div dj-root>{% for key in live_tasks %}<i>{{ key }}</i>{% endfor %}" + LIST + "</div>"
    )

    @push_handler
    def refresh(self, **kwargs):
        super().refresh(**kwargs)
        self._load_live_tasks()


class PerTenant(TenantMixin, _Base):
    """Two tenants on one host and URL, told apart by something outside the render."""

    template = "<div dj-root><i>{{ mine }}</i>" + LIST + "</div>"

    def resolve_tenant(self, request):
        return TenantInfo("acme" if request.user.username == "ann" else "zeta")

    def get_context_data(self, **kwargs):
        current = get_current_tenant()
        mine = "%s/%s" % (self.tenant.id, current.id if current else "")
        return super().get_context_data(mine=mine, **kwargs)


class IslandReadsUser(_Base):
    """The island is loaded once, by the page's own render, and reads the user there.
    The next render reuses its markup, so it reads nothing private itself."""

    template = "<div dj-root>{{ mine }}" + LIST + "</div>"

    @island("mine.html")
    def mine(self):
        return {"me": self.request.user.username}


class HasIsland(Shared):
    template = "<div dj-root><b>{{ n }}</b>{{ rows }}</div>"

    @island("rows.html")
    def rows(self):
        return {"groups": Group.objects.order_by("id")}


PER_VIEWER = [
    IslandReadsUser,
    ReadsUserInCode,
    ReadsSessionInCode,
    ReadsRequestDict,
    ReadsUserInTemplate,
    ReadsUserInRow,
    ReadsRequest,
    CopiesUser,
    ReadsProcessor,
]

urlpatterns = [
    *(
        path("%s/" % view.__name__.lower(), view.as_view())
        for view in [
            *PER_VIEWER,
            Shared,
            BranchesOnUser,
            ReadsPerms,
            HasCsrf,
            ChangesItself,
            PerTenant,
            HasIsland,
            ShowsTasks,
        ]
    ),
    path("publicrequest/<int:board>/", PublicRequest.as_view()),
    path("djust/", include(sse_urlpatterns)),
]


def inbox(request):
    user = getattr(request, "user", None)
    return {"inbox": "inbox of %s" % (user.username if user is not None else "nobody")}


@pytest.fixture(autouse=True)
def _setup(settings, monkeypatch, tmp_path):
    (tmp_path / "mine.html").write_text("<i>{{ me }}</i>")
    (tmp_path / "rows.html").write_text(LIST)
    settings.TEMPLATES = copy.deepcopy(settings.TEMPLATES)
    settings.TEMPLATES[0]["DIRS"].insert(0, str(tmp_path))
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["*"]
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]
    monkeypatch.setattr(sse, "_SESSION_LINGER_S", 0)
    for registry in (_shared_render._slots, _shared_render._solo_until, _shared_render._said):
        registry.clear()
    RENDERS.clear()
    VIEWS.clear()
    yield
    _live_queries._dispatcher.flush()
    _live_queries._registered.clear()
    engines._engines = {}


NAMES = ("ann", "bob", "cyd")


async def _open(view, transport="ws", names=NAMES, url=None):
    pages = []
    for name in names:
        user, _ = await User.objects.aget_or_create(username=name)
        page = await sync_to_async(open_live_page)(url or "/%s/" % view.__name__.lower(), user=user)
        pages.append(
            await (page.connect(timeout=10) if transport == "ws" else page.connect_sse(timeout=10))
        )
    RENDERS.clear()
    return pages


async def _push(view, pages, **kwargs):
    """Push to every page; what each was sent, as text."""
    await apush_to_view("%s.%s" % (__name__, view.__name__), handler="refresh", **kwargs)
    return [json.dumps(await page.receive(("render",), timeout=5)) for page in pages]


async def _close(pages):
    for page in pages:
        await page.close()


def _live_views():
    """The views on the sockets: each page load mounts one for the GET and one for its socket."""
    return VIEWS[1::2]


def _held(view):
    """The page as the server believes this viewer's browser shows it."""
    return view._rust_view.shared_render().html


add_group = sync_to_async(lambda name: Group.objects.create(name=name))
both = pytest.mark.parametrize("transport", ["ws", "sse"])


async def test_one_render_serves_every_viewer():
    pages = await _open(Shared)
    await add_group("news")
    sent = await _push(Shared, pages)
    assert all("news" in frame for frame in sent)
    assert len(RENDERS) == 1
    await _close(pages)


async def test_every_push_shows_what_was_written_before_it():
    pages = await _open(Shared)
    for i in range(4):
        await add_group("round-%d" % i)
        assert all("round-%d" % i in frame for frame in await _push(Shared, pages))
    assert len(RENDERS) == 4
    await _close(pages)


async def test_a_viewer_who_joined_later_shares_too():
    """Its page has the same content, but numbered differently."""
    first = await _open(Shared, names=("ann",))
    await add_group("one")
    await _push(Shared, first)
    pages = first + await _open(Shared, names=("bob",))
    await add_group("two")
    assert all("two" in frame for frame in await _push(Shared, pages))
    assert len(RENDERS) == 1
    assert _held(_live_views()[0]) == _held(_live_views()[1])
    await _close(pages)


async def test_a_viewer_who_took_a_render_goes_on_by_itself():
    """Its next event renders from its own values, also one that puts back what it last sent."""
    pages = await _open(Shared)
    group = await add_group("before")
    await _push(Shared, pages)
    await Group.objects.filter(pk=group.pk).aupdate(name="after")
    await _push(Shared, pages)
    await Group.objects.filter(pk=group.pk).aupdate(name="before")
    for page in pages:
        frame = await page.send_event("bump")
        assert "before" in json.dumps(frame)
    for view in _live_views():
        assert "<li>before</li>" in _held(view) and "<b>1</b>" in _held(view)
    RENDERS.clear()
    await add_group("together-again")
    assert all("together-again" in frame for frame in await _push(Shared, pages))
    assert len(RENDERS) == 1
    await _close(pages)


async def test_views_in_different_states_are_rendered_apart():
    pages = await _open(Shared)
    await pages[0].send_event("bump")
    RENDERS.clear()
    await add_group("news")
    await _push(Shared, pages)
    assert len(RENDERS) == 2  # ann alone; bob and cyd together
    assert ["<b>1</b>" in _held(v) for v in _live_views()] == [True, False, False]
    await _close(pages)


@pytest.mark.parametrize("view", PER_VIEWER)
async def test_a_page_about_the_viewer_is_never_shared(view, settings):
    settings.TEMPLATES = copy.deepcopy(settings.TEMPLATES)
    settings.TEMPLATES[0]["OPTIONS"]["context_processors"] = [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
    ]
    if view is ReadsProcessor:  # it alone: its value tells any two viewers apart
        settings.TEMPLATES[0]["OPTIONS"]["context_processors"].append("%s.inbox" % __name__)
    pages = await _open(view)
    for written in ("first", "second"):
        await add_group(written)
        sent = await _push(view, pages)
        for name, frame in zip(NAMES, sent):
            assert written in frame
            for other in set(NAMES) - {name}:
                assert other not in frame
    for name, held in zip(NAMES, map(_held, _live_views())):
        assert "second" in held and name in held
    await _close(pages)


async def test_a_branch_on_the_user_is_never_shared():
    await User.objects.acreate(username="root")
    pages = await _open(BranchesOnUser, names=("root", "ann"))
    await add_group("row")
    root, other = await _push(BranchesOnUser, pages)
    assert "root-only" in root
    assert "row" in other and "root-only" not in other
    await _close(pages)


async def test_a_permission_check_is_never_shared():
    await User.objects.acreate(username="root", is_superuser=True)
    pages = await _open(ReadsPerms, names=("root", "ann"))
    await add_group("row")
    await _push(ReadsPerms, pages)
    assert ["may-add" in _held(v) for v in _live_views()] == [True, False]
    await _close(pages)


async def test_background_tasks_stay_with_their_owner():
    pages = await _open(ShowsTasks)
    now = timezone.now()
    for view, name in zip(_live_views(), NAMES):
        await LiveTaskRun.objects.acreate(
            slot=name,
            scope=view._live_task_scope(),
            key="export-" + name,
            run_id=name,
            created_at=now,
            updated_at=now,
        )
    await add_group("news")
    sent = await _push(ShowsTasks, pages)
    for name, frame, view in zip(NAMES, sent, _live_views()):
        assert "news" in frame
        others = [other for other in NAMES if other != name]
        assert "export-" + name in _held(view)
        assert not any("export-" + other in _held(view) + frame for other in others)
    await _close(pages)


async def test_tenants_are_rendered_apart():
    pages = await _open(PerTenant)
    await add_group("row")
    await _push(PerTenant, pages)
    shown = [_held(v).split("<i>")[1].split("/")[0] for v in _live_views()]
    assert shown == ["acme", "zeta", "zeta"]
    assert len(RENDERS) == 2
    await _close(pages)


async def test_a_csrf_token_is_never_shared():
    pages = await _open(HasCsrf)
    await add_group("row")
    assert all("row" in frame for frame in await _push(HasCsrf, pages))
    assert len({_held(v) for v in _live_views()}) == 3
    await _close(pages)


async def test_a_render_that_changes_the_view_is_not_shared():
    pages = await _open(ChangesItself)
    await add_group("row")
    await _push(ChangesItself, pages)
    assert set(_live_views()) <= set(RENDERS)
    await _close(pages)


async def test_the_address_may_be_read_and_must_match(caplog):
    one = await _open(PublicRequest, url="/publicrequest/1/")
    two = await _open(PublicRequest, url="/publicrequest/2/")
    await add_group("row")
    await _push(PublicRequest, one + two)
    assert len(RENDERS) == 2
    assert not [r for r in caplog.records if "shared_render" in r.getMessage()]
    await _close(one + two)


async def test_the_reason_is_logged_once(caplog):
    pages = await _open(ReadsUserInCode)
    for name in ("a", "b"):
        await add_group(name)
        await _push(ReadsUserInCode, pages)
    said = [r.getMessage() for r in caplog.records if "shared_render" in r.getMessage()]
    assert said == [
        "ReadsUserInCode sets shared_render, but its render reads request.user: "
        "it is rendered for each viewer instead."
    ]
    await _close(pages)


@both
async def test_live_queries_share(settings, transport):
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": True}
    pages = await _open(Shared, transport)
    await add_group("from-a-task")
    for page in pages:
        assert "from-a-task" in json.dumps(await page.receive(("render",), timeout=5))
    assert len(RENDERS) == 1
    # Those who did not render still know which tables the page reads.
    await add_group("again")
    for page in pages:
        assert "again" in json.dumps(await page.receive(("render",), timeout=5))
    assert len(RENDERS) == 2
    await _close(pages)


class _Viewer:
    def __init__(self, synced=0.0):
        self._djust_synced_at = synced


@pytest.mark.parametrize(
    ("needs", "synced", "served"),
    [
        ([("p1", 101.0)], 0.0, True),  # the push that render was made for
        ([("p2", 101.0)], 0.0, False),  # another push, received after it began
        ([("p2", 99.0)], 0.0, True),  # received before it began
        ([("p1", 101.0), ("p2", 101.0)], 0.0, False),
        ([(None, 99.0)], 100.5, False),  # this viewer has rendered since
        ([(None, 101.0)], 0.0, False),
    ],
)
async def test_nobody_is_shown_older_data(needs, synced, served):
    offer = _shared_render._Offer(100.0, frozenset({"p1"}), None, None, None)
    assert _shared_render._serves(offer, needs, _Viewer(synced), 102.0) is served


async def test_queued_pushes_still_coalesce():
    first, second = {"handler": "x", "share_id": "a"}, {"handler": "x", "share_id": "b"}
    _shared_render.arrived(first)
    _shared_render.arrived(second)
    assert first == second
    _shared_render.superseded(second)
    assert second["djust_told"].share_id is None
    assert second["djust_told"].at <= time.monotonic()


async def test_a_page_with_islands_goes_on_updating(settings, caplog):
    settings.DJUST_CONFIG = {**settings.DJUST_CONFIG, "live_queries": True}
    pages = await _open(HasIsland)
    for name in ("one", "two"):
        await add_group(name)
        for page in pages:
            assert name in json.dumps((await page.receive(("render",), timeout=5))["patches"])
    assert [r.message for r in caplog.records if "shared_render" in r.message] == [
        "HasIsland sets shared_render, but it has islands: it is rendered for each viewer instead."
    ]
    await _close(pages)
