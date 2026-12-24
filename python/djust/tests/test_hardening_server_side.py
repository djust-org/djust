"""Checks a client must not get around: who may reach a view, what one message
may cost, and what one visitor's data may be shared with.

Each test names the wrong behaviour it saw before.
"""

import gc
import re
import struct
import threading
import uuid
import weakref
from types import ModuleType, SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import include, path

from djust import LiveView, event_handler, state, websocket
from djust.api.dispatch import dispatch_api, dispatch_server_function, reset_rate_buckets
from djust.api.registry import register_api_view, reset_registry
from djust.components.base import LiveComponent
from djust.decorators import server_function
from djust.middleware import DjustMainOnlyMiddleware
from djust.uploads import FRAME_CHUNK, UploadManager, UploadMixin

MOUNTED: list = []


# -- the HTTP API ------------------------------------------------------------


class _Mounts(LiveView):
    exposure_policy = "explicit"
    template_name = None

    def mount(self, request, **kwargs):
        MOUNTED.append(type(self).__name__)

    @event_handler(expose_api=True)
    def ping(self, **kwargs):
        return "pong"

    @server_function
    def call(self, **kwargs):
        return "pong"


class LoginOnly(_Mounts):
    api_name = "hardening.login"
    login_required = True


def _to_onboarding(view, request, **kwargs):
    return "/onboarding/"


class Hooked(_Mounts):
    api_name = "hardening.hooked"
    on_mount = [_to_onboarding]


@pytest.fixture
def api():
    reset_registry()
    reset_rate_buckets()
    MOUNTED.clear()
    register_api_view("hardening.login", LoginOnly)
    register_api_view("hardening.hooked", Hooked)
    yield
    reset_registry()
    reset_rate_buckets()


def _post(user):
    request = RequestFactory().post("/x/", data=b"{}", content_type="application/json")
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
    request.user = user
    request._dont_enforce_csrf_checks = True
    return request


def _user(name, **kwargs):
    return get_user_model().objects.create_user(name, password="x", **kwargs)


@pytest.mark.django_db
@pytest.mark.parametrize("call, name", [(dispatch_api, "ping"), (dispatch_server_function, "call")])
def test_the_api_checks_access_before_it_mounts(api, call, name):
    """mount() ran, with its queries and side effects, for a refused caller."""
    assert call(_post(AnonymousUser()), "hardening.login", name).status_code == 401
    assert MOUNTED == []
    assert call(_post(_user("api")), "hardening.login", name).status_code == 200
    assert MOUNTED == ["LoginOnly"]


@pytest.mark.django_db
@pytest.mark.parametrize("call, name", [(dispatch_api, "ping"), (dispatch_server_function, "call")])
def test_the_api_runs_the_on_mount_hooks(api, call, name):
    """A hook that turns the visitor away on a page did not run at all here."""
    assert call(_post(_user("hook")), "hardening.hooked", name).status_code == 403
    assert MOUNTED == []


# -- the socket's own limits -------------------------------------------------


async def _connect(**scope):
    from channels.testing import WebsocketCommunicator

    communicator = WebsocketCommunicator(websocket.LiveViewConsumer.as_asgi(), "/ws/")
    communicator.scope["user"] = AnonymousUser()
    communicator.scope.update(scope)
    return communicator, (await communicator.connect())[0]


@pytest.mark.django_db(transaction=True)
async def test_a_refused_connection_gives_no_slot_back(monkeypatch):
    """disconnect() of the refused socket freed the slot of an accepted one."""
    from djust.rate_limit import ip_tracker

    ip = "203.0.113.77"
    limits = {"rate_limit": {"max_connections_per_ip": 1}}
    real = websocket.djust_config.get
    monkeypatch.setattr(
        websocket.djust_config, "get", lambda key, *d: limits.get(key) or real(key, *d)
    )
    held, connected = await _connect(client=[ip, 1])
    assert connected
    try:
        for _ in range(2):
            refused, _ = await _connect(client=[ip, 2])
            assert (await refused.receive_output())["code"] == 4429
            await refused.disconnect()
        assert ip_tracker._connections.get(ip) == 1
    finally:
        await held.disconnect()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("frame", ["not json", "[1, 2]", "x" * 70_000])
async def test_every_frame_costs_a_message(frame):
    """Frames that failed to parse, or were too large, were free."""
    from djust.rate_limit import ConnectionRateLimiter

    communicator, connected = await _connect()
    assert connected
    await communicator.receive_json_from()
    charged = []
    original = ConnectionRateLimiter.check
    try:
        ConnectionRateLimiter.check = lambda self, name: (
            charged.append(name) or original(self, name)
        )
        await communicator.send_to(text_data=frame)
        assert (await communicator.receive_json_from(timeout=5))["type"] == "error"
    finally:
        ConnectionRateLimiter.check = original
        await communicator.disconnect()
    assert charged == ["unknown"]


async def test_a_batch_mounts_no_more_views_than_a_connection_holds():
    """One message could ask for any number of mounts, also of one target."""
    mounted = []

    class _Consumer:
        _max_slots = staticmethod(lambda: 3)

        async def _mount_one(self, data, *args, **kwargs):
            mounted.append(data.get("target_id"))
            return True, {}, None, None, None

    entries = [{"view": "a.B", "target_id": "t%d" % i} for i in range(6)]
    entries[1]["target_id"] = "t0"
    failures: list = []
    run = websocket.LiveViewConsumer._mount_batch_entries
    await run(_Consumer(), entries, None, [], failures, [], [])
    assert mounted == ["t0", "t2"]
    errors = [(f["target_id"], f["error"]) for f in failures]
    assert ("t0", "mount_batch names this target twice") in errors
    assert [t for t, e in errors if e == "Too many views on this connection"] == ["t3", "t4", "t5"]

    # Entries without an id name no target twice: each gets one of its own.
    mounted.clear()
    failures.clear()
    await run(_Consumer(), [{"view": "a.B"}, {"view": "a.C"}], None, [], failures, [], [])
    assert mounted == [None, None] and not failures


# -- uploads -----------------------------------------------------------------


def test_a_slot_of_types_refuses_a_file_that_sends_none():
    """With no type sent, a MIME-only ``accept`` accepted any file."""
    manager = UploadManager()
    manager.configure("photo", accept="image/png", max_entries=5)
    assert manager.register_entry("photo", str(uuid.uuid4()), "a.exe", "", 10) is None
    assert manager.register_entry("photo", str(uuid.uuid4()), "a", "", 10) is None
    assert manager.register_entry("photo", str(uuid.uuid4()), "a.png", "", 10) is not None


def test_a_page_view_makes_no_upload_directory(monkeypatch):
    """Every GET of a page with an upload slot left an empty directory behind."""
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kw: pytest.fail("made a directory"))
    UploadManager().configure("photo", accept=".png")


class UploadPage(UploadMixin, LiveView):
    exposure_policy = "explicit"
    login_required = True
    template = "<div dj-root>x</div>"

    def mount(self, request, **kwargs):
        self.allow_upload("doc", accept=".txt", max_entries=5)


class LegacyUploadPage(UploadPage):
    exposure_policy = "legacy"


class SecretWidget(LiveComponent):
    template = "<i>{{ n }}</i>"

    def mount(self, **kwargs):
        self.n = 1


class HttpPage(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root>{{ n }}{{ presenter }}</div>"
    n = state(0)

    def mount(self, request, **kwargs):
        HTTP_VIEWS.append(weakref.ref(self))

    def get_context_data(self, **kwargs):
        return super().get_context_data(presenter=Presenter(self), **kwargs)


class Presenter:
    def __init__(self, view):
        self.view = view

    def __str__(self):
        return "p"


HTTP_VIEWS: list = []
urlpatterns = [
    path("up/", UploadPage.as_view()),
    path("legacy-up/", LegacyUploadPage.as_view()),
    path("page/", HttpPage.as_view()),
    path("gallery/", include("djust.components.gallery.urls")),
]
SITE = {
    "ROOT_URLCONF": __name__,
    "ALLOWED_HOSTS": ["*"],
    "DEBUG": False,
    "LIVEVIEW_ALLOWED_MODULES": [__name__],
}


def _register(ref):
    return {
        "type": "upload_register",
        "upload_name": "doc",
        "ref": ref,
        "client_name": "a.txt",
        "client_type": "text/plain",
        "client_size": 40,
    }


def _chunk(ref, i):
    return bytes([FRAME_CHUNK]) + uuid.UUID(ref).bytes + struct.pack(">I", i) + b"1234"


async def _receive(socket, *types):
    while True:
        frame = await socket.receive_json_from(timeout=5)
        if frame["type"] in types:
            return frame


async def _upload_page(name, view="UploadPage", url="/up/"):
    """A logged-in browser with the upload page mounted on a socket."""
    client = Client()
    await sync_to_async(client.force_login)(await sync_to_async(_user)(name))
    session = client.session
    user = await sync_to_async(get_user_model().objects.get)(username=name)
    socket, connected = await _connect(session=session, user=user)
    assert connected
    await socket.send_json_to(
        {"type": "mount", "view": __name__ + "." + view, "url": url, "params": {}}
    )
    frame = await _receive(socket, "mount", "error")
    assert frame["type"] == "mount", frame
    return socket, session


@pytest.mark.django_db(transaction=True)
async def test_an_upload_stops_when_the_session_ends(monkeypatch):
    """After a logout elsewhere the open page could go on uploading."""
    now = [1000.0]
    monkeypatch.setattr(websocket, "_upload_clock", lambda: now[0])
    with override_settings(**SITE):
        socket, session = await _upload_page("uploader")
        ref = str(uuid.uuid4())
        await socket.send_json_to(_register(ref))
        await _receive(socket, "upload_registered")
        await socket.send_to(bytes_data=_chunk(ref, 0))
        await _receive(socket, "upload_progress")
        await sync_to_async(session.delete)()
        now[0] += websocket.UPLOAD_AUTH_INTERVAL_S + 1
        await socket.send_to(bytes_data=_chunk(ref, 1))
        frame = await _receive(socket, "upload_progress", "error")
        assert frame.get("code") == "permission_denied", frame
        await socket.disconnect()

        socket, session = await _upload_page("uploader2")
        await sync_to_async(session.delete)()
        await socket.send_json_to(_register(str(uuid.uuid4())))
        frame = await _receive(socket, "upload_registered", "error")
        assert frame.get("code") == "permission_denied", frame
        await socket.disconnect()

        socket, session = await _upload_page("uploader3")
        await sync_to_async(session.delete)()
        await socket.send_json_to({"type": "upload_resume", "ref": str(uuid.uuid4())})
        frame = await _receive(socket, "upload_resumed", "error")
        assert frame.get("code") == "permission_denied", frame
        await socket.disconnect()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("step", ["register", "chunk", "resume"])
async def test_a_legacy_upload_follows_reauth_on_event(step):
    """With ``reauth_on_event`` a logout stopped a legacy view's events, not its uploads."""
    from djust.config import config

    before = {key: config.get(key) for key in ("reauth_on_event", "reauth_server_turn_interval")}
    config.set("reauth_on_event", True)
    config.set("reauth_server_turn_interval", 0)
    try:
        with override_settings(**SITE):
            socket, session = await _upload_page("old" + step, "LegacyUploadPage", "/legacy-up/")
            ref = str(uuid.uuid4())
            await socket.send_json_to(_register(ref))
            await _receive(socket, "upload_registered")
            await sync_to_async(session.delete)()
            if step == "register":
                await socket.send_json_to(_register(str(uuid.uuid4())))
            elif step == "chunk":
                await socket.send_to(bytes_data=_chunk(ref, 0))
            else:
                await socket.send_json_to({"type": "upload_resume", "ref": ref})
            answers = ("upload_registered", "upload_progress", "upload_resumed", "navigate")
            assert (await _receive(socket, *answers))["type"] == "navigate"
            await socket.disconnect()
    finally:
        for key, value in before.items():
            config.set(key, value)


# -- responses, caches and logs ----------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"HTTP_X_DJUST_MAIN_ONLY": "1"}])
def test_the_main_only_answer_varies_on_its_header(headers):
    """A shared cache could serve the fragment for the whole page."""
    inner = HttpResponse("<html><body><main>x</main></body></html>")
    response = DjustMainOnlyMiddleware(lambda r: inner)(RequestFactory().get("/", **headers))
    assert "X-Djust-Main-Only" in response["Vary"]


def test_a_redis_client_is_logged_without_its_password():
    from djust._log_utils import redis_label

    options = {"host": "cache", "port": 6379, "db": 2, "password": "hunter2"}
    client = SimpleNamespace(connection_pool=SimpleNamespace(connection_kwargs=options))
    assert redis_label(client) == "cache:6379/2"


# -- one visitor's data in another's page ------------------------------------


def test_temporary_assigns_are_not_shared_between_sessions():
    """The nested lists of the class's declaration were handed to every view."""

    class Feed(LiveView):
        exposure_policy = "explicit"
        temporary_assigns = {"feed": {"items": []}}

    first, second = Feed(), Feed()
    for view in (first, second):
        view._initialize_temporary_assigns()
    first.feed["items"].append("private")
    assert second.feed == {"items": []}
    first._reset_temporary_assigns()
    first.feed["items"].append("private")
    assert Feed.temporary_assigns == {"feed": {"items": []}}


def test_a_default_that_cannot_be_copied_is_shared():
    """A lock or a client in a declared default must not stop the view."""
    from djust.utils import copy_default

    declared = {"lock": threading.Lock(), "items": []}
    copied = copy_default(declared)
    assert copied["lock"] is declared["lock"]
    assert copied["items"] == [] and copied["items"] is not declared["items"]


@pytest.mark.django_db
def test_the_gallery_is_for_staff_outside_debug():
    with override_settings(**SITE):
        client = Client()
        assert client.get("/gallery/").status_code in (302, 403)
        client.force_login(_user("staff", is_staff=True))
        assert client.get("/gallery/").status_code == 200


def test_render_slot_escapes_a_dict_that_is_no_slot():
    """Any dict with a ``content`` key was printed unescaped."""
    from django.utils.safestring import SafeString

    from djust.components.function_component import RenderSlotTagHandler, _SLOT_ENTRY_KEYS

    render = RenderSlotTagHandler._render_value
    assert not isinstance(render({"content": "<script>"}), SafeString)
    slot = dict.fromkeys(_SLOT_ENTRY_KEYS, "")
    slot["content"] = "<b>x</b>"
    assert isinstance(render(slot), SafeString)


# -- the admin ---------------------------------------------------------------


def test_an_admin_page_requires_its_permission():
    from djust.admin_ext import views

    class Page(views.AdminBaseMixin):
        _admin_config = lambda self: {"permission": "app.view_thing"}  # noqa: E731
        _admin_site = SimpleNamespace(has_permission=lambda request: True)

    def request(allowed):
        user = SimpleNamespace(
            is_authenticated=True, is_staff=True, is_active=True, has_perm=lambda p: allowed
        )
        return SimpleNamespace(user=user)

    Page().check_permissions(request(True))
    with pytest.raises(PermissionDenied):
        Page().check_permissions(request(False))


# -- the process -------------------------------------------------------------


@pytest.mark.django_db
def test_a_page_served_over_http_is_freed():
    """A context object that holds the view kept both alive for good."""
    HTTP_VIEWS.clear()
    with override_settings(**SITE):
        for _ in range(5):
            assert Client().get("/page/").status_code == 200
    gc.collect()
    assert len(HTTP_VIEWS) >= 5
    assert [ref for ref in HTTP_VIEWS if ref() is not None] == []


class Node:
    def __init__(self, child=None):
        self.child = child
        self.name = "n"


@pytest.fixture
def tree_engine(tmp_path):
    from django.template import engines

    (tmp_path / "node.html").write_text(
        "{% if node %}{% with n=node %}.{% include 'node.html' with node=n.child %}"
        "{% endwith %}{% endif %}"
    )
    with override_settings(
        TEMPLATES=[
            {"BACKEND": "djust.template.backend.DjustTemplateBackend", "DIRS": [str(tmp_path)]}
        ]
    ):
        yield engines.all()[0]


def test_a_deep_recursive_include_renders_or_raises(tree_engine):
    """Some 400 levels of a model tree crashed the worker process."""

    def tree(depth):
        node = None
        for _ in range(depth):
            node = Node(node)
        return node

    template = tree_engine.get_template("node.html")
    assert template.render({"node": tree(600)}).count(".") == 600
    with pytest.raises(RecursionError):
        template.render({"node": tree(3000)})


def test_the_deploy_login_is_sent_only_to_its_own_server(monkeypatch):
    """``--server`` sent the saved token to whatever server was named."""
    import click

    from djust import deploy_cli

    monkeypatch.setattr(
        deploy_cli, "load_credentials", lambda: {"token": "t", "server_url": "https://a.example"}
    )
    monkeypatch.setattr(deploy_cli.requests, "get", lambda *a, **k: pytest.fail("sent the token"))
    with pytest.raises(click.ClickException, match="a.example"):
        deploy_cli._ensure_logged_in("https://b.example", interactive=False)


def _urlconf(patterns):
    module = ModuleType("hardening_urls")
    module.urlpatterns = patterns
    return module


def test_presence_groups_of_two_keys_are_never_the_same():
    """``a:b`` and ``a_b`` shared one group: each room heard the other's events."""
    from channels.layers import InMemoryChannelLayer

    from djust.presence import PresenceManager

    keys = ["room:1", "room_1", "room 1", "josé", "a@b.c", "{x}", "x", "", "k" * 300]
    names = [PresenceManager.presence_group_name(key) for key in keys]
    assert len(set(names)) == len(keys)
    assert all(InMemoryChannelLayer().valid_group_name(name) for name in names)


def test_a_declared_component_default_is_copied_for_each_view():
    """A list in a class-level component's declaration was one object for all views."""
    from djust.components.descriptors import Accordion

    declared = {"open": ["a"]}

    class Page(LiveView):
        exposure_policy = "explicit"
        panel = Accordion()

    Page.__dict__["panel"]._descriptor_defaults = {"active": declared}
    first, second = Page(), Page()
    first.panel.state.active["open"].append("b")
    assert second.panel.state.active == {"open": ["a"]}
    assert declared == {"open": ["a"]}


@pytest.mark.django_db
def test_rows_of_two_models_keep_their_own_relations():
    """Rows with equal ids in one list got each other's related objects."""
    from django.contrib.admin.models import ADDITION, LogEntry
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType

    permission = Permission.objects.select_related(None).order_by("pk").first()
    other = ContentType.objects.exclude(pk=permission.content_type_id).first()
    LogEntry.objects.create(
        pk=permission.pk,
        user=_user("logged"),
        content_type=other,
        object_id="1",
        object_repr="x",
        action_flag=ADDITION,
    )

    class Feed(LiveView):
        template = "<div dj-root>{% for r in rows %}[{{ r.content_type.model }}]{% endfor %}</div>"

        def mount(self, request, **kwargs):
            self.rows = [Permission.objects.get(pk=permission.pk), LogEntry.objects.get()]

    request = RequestFactory().get("/")
    SessionMiddleware(lambda r: None).process_request(request)
    request.user = AnonymousUser()
    html = Feed.as_view()(request).content.decode()
    assert "[%s][%s]" % (permission.content_type.model, other.model) in html


@pytest.mark.django_db
def test_the_admin_logs_out_on_a_post_only():
    """An image or link on another site logged the administrator out."""
    from django.contrib.auth.models import Group

    from djust.admin_ext import DjustAdminSite, DjustModelAdmin

    site = DjustAdminSite(name="hardening_admin")
    site.register(Group, DjustModelAdmin)
    urls = _urlconf([path("staff/", site.urls)])
    middleware = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
    ]
    with override_settings(ROOT_URLCONF=urls, ALLOWED_HOSTS=["*"], MIDDLEWARE=middleware):
        client = Client(enforce_csrf_checks=True)
        client.force_login(_user("boss", is_staff=True, is_superuser=True))
        page = client.get("/staff/logout/").content.decode()
        assert "_auth_user_id" in client.session
        assert "csrfmiddlewaretoken" in page
        assert client.post("/staff/logout/").status_code == 403
        token = re.search(r"csrfmiddlewaretoken. value=.([^\"']+)", page).group(1)
        client.post("/staff/logout/", {"csrfmiddlewaretoken": token})
        assert "_auth_user_id" not in client.session


def test_a_gated_live_session_route_is_not_sent_to_a_visitor(monkeypatch):
    """A route known only through live_session() was sent to everybody."""
    from djust import routing

    session = routing.live_session("/app", [path("secret/", LoginOnly.as_view(), name="s")])
    assert session
    urls = _urlconf([])
    request = SimpleNamespace(user=AnonymousUser())
    with override_settings(ROOT_URLCONF=urls):
        routing._reset_route_map_cache()
        try:
            assert "LoginOnly" not in (routing.get_route_map_script(request) or "")
        finally:
            routing.live_session._route_maps.pop("/app", None)
            routing.live_session._route_gating.pop("/app", None)
            routing._reset_route_map_cache()


def test_the_route_map_takes_the_view_the_urlconf_serves():
    """A live_session() entry with the same path replaced it, and escaped its gate."""
    from djust import routing

    routing.live_session("", [path("same/", HttpPage.as_view(), name="s")])
    urls = _urlconf([path("same/", LoginOnly.as_view())])
    try:
        for user, shown in (
            (AnonymousUser(), False),
            (SimpleNamespace(is_authenticated=True), True),
        ):
            with override_settings(ROOT_URLCONF=urls):
                routing._reset_route_map_cache()
                script = routing.get_route_map_script(SimpleNamespace(user=user)) or ""
            assert "HttpPage" not in script
            assert ("LoginOnly" in script) is shown
    finally:
        routing.live_session._route_maps.pop("", None)
        routing.live_session._route_gating.pop("", None)
        routing._reset_route_map_cache()
