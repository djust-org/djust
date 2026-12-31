"""A LiveView served as an MCP App (``djust.mcp.apps``), over a real MCP client session."""

import asyncio
import base64
import json
import time
import uuid
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp")

from asgiref.sync import sync_to_async  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.contrib.sessions.models import Session  # noqa: E402

from django.urls import clear_url_caches, path  # noqa: E402

from djust import LiveView, state  # noqa: E402
from djust._internal.transport.protocol import PROTOCOL_VERSION  # noqa: E402
from djust.decorators import event_handler, permission_required  # noqa: E402
from djust.mcp import _app_actions, _app_assets, _app_sessions, apps  # noqa: E402
from djust.mcp._sdk import load_sdk  # noqa: E402
from djust.mcp.apps import add_live_view  # noqa: E402
from djust.push import apush_to_view  # noqa: E402
from djust.uploads import UploadMixin  # noqa: E402

try:
    from mcp import Client  # version 2 of the mcp package
except ImportError:
    Client = None

pytestmark = pytest.mark.django_db(transaction=True)

DISCONNECTED = []


class CounterApp(LiveView):
    template = """<div dj-root><h1>Hello {{ who }}</h1><style>.x{}</style>
      <p id="n">{{ count }}</p><p>{{ note }}</p>
      <button dj-click="add">+</button></div>"""

    who = state("")
    count = state(0)
    note = state("")

    def mount(self, request, who: str = "you", start: int = 0, **kwargs):
        self.who = who
        self.count = start

    @event_handler()
    def add(self, by: int = 1):
        self.count += by

    @event_handler()
    def later(self):
        self.start_async(self._later)

    def _later(self):
        self.note = "finished"

    @event_handler()
    def slow(self):
        self.start_async(self._slow)

    def _slow(self):
        time.sleep(0.3)
        self.note = "slow work done"

    def disconnected(self):
        DISCONNECTED.append(self.who)


class OrdersApp(LiveView):
    template = "<div dj-root><p>{{ who }}</p><p>shipped {{ shipped }}</p></div>"

    who = state("")
    shipped = state("")

    def mount(self, request, who: str = "", **kwargs):
        self.who = who

    @event_handler()
    def ship(self, order: int, note: str = ""):
        """Mark an order shipped."""
        self.shipped += "%d%s " % (order, note)

    @event_handler()
    def fail(self):
        raise RuntimeError("secret detail")

    @permission_required("auth.add_user")
    @event_handler()
    def staff_only(self):
        self.shipped = "by staff"

    @event_handler()
    def slow(self):
        time.sleep(0.5)
        self.shipped = "slowly"

    @event_handler()
    def not_offered(self):
        self.shipped = "never"

    def no_handler(self):
        self.shipped = "never"


class FilesApp(UploadMixin, LiveView):
    template = """<div dj-root><p>{{ names }}</p><p>{{ clicks }}</p>
      <input type="file" dj-upload="papers"></div>"""

    names = state("")
    clicks = state(0)

    def mount(self, request, **kwargs):
        self.allow_upload("papers", accept=".txt", max_file_size=200_000)

    def handle_upload_finished(self, name, entry):
        with entry.file as content:
            self.names += "%s:%d " % (entry.client_name, len(content.read()))

    @event_handler()
    def click(self):
        self.clicks += 1


class ListApp(LiveView):
    template = """<div dj-root><p>{{ who }}</p><p>page {{ page }}</p><p>sort {{ sort }}</p>
      <p>at {{ at }}</p></div>"""

    who = state("")
    page = state("1")
    sort = state("")
    at = state("")

    def mount(self, request, who: str = "", **kwargs):
        self.who = who

    def handle_params(self, params, uri, **kwargs):
        self.page = params.get("page", "1")
        self.sort = params.get("sort", "")
        self.at = uri

    @event_handler()
    def later(self):
        self.live_patch(params={"page": 9})

    @event_handler()
    def leave(self, to: str = ""):
        self.live_redirect(to)


class DetailApp(LiveView):
    template = "<div dj-root><p>order {{ pk }}</p><p>{{ clicks }}</p></div>"

    pk = state(0)
    clicks = state(0)

    def mount(self, request, pk: int = 0, **kwargs):
        self.pk = pk

    @event_handler()
    def click(self):
        self.clicks += 1


urlpatterns = [
    path("list/", ListApp.as_view()),
    path("orders/<int:pk>/", DetailApp.as_view()),
    path("members/", lambda request: None),
]


class ClockApp(LiveView):
    template = "<div dj-root><p>{{ ticks }}</p></div>"
    tick_every = 0.05

    ticks = state(0)

    def handle_tick(self):
        self.ticks += 1


class OtherApp(LiveView):
    template = "<div dj-root>other view</div>"


class MembersApp(LiveView):
    login_required = True
    template = "<div dj-root><p>Member {{ member }}</p><p>{{ clicks }}</p></div>"

    member = state("")
    clicks = state(0)

    def mount(self, request, **kwargs):
        self.member = request.user.username

    @event_handler()
    def click(self):
        self.clicks += 1


def _server(view=CounterApp, **options):
    server = load_sdk().Server("test")
    options = {"name": "show", "description": "Show it.", **options}
    add_live_view(server, view, **options)
    return server


@asynccontextmanager
async def _client(server):
    if Client is not None:
        async with Client(server) as client:
            yield client
        return
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(server._mcp_server) as client:
        yield client


def _wire(result):
    """A result as sent: version 2 renamed its Python attributes to snake_case."""
    return result.model_dump(mode="json", by_alias=True)


def _is_error(result):
    return bool(_wire(result).get("isError"))


async def _socket(client, tool="show_socket", **payload):
    result = await client.call_tool(tool, payload)
    text = result.content[0].text
    if _is_error(result):
        raise RuntimeError(text)
    reply = json.loads(text)
    reply["frames"] = [json.loads(frame) for frame in reply["frames"]]
    return reply


def _mount(**fields):
    return json.dumps(
        {"type": "mount", "view": "x", "url": "/", "protocol": PROTOCOL_VERSION, **fields}
    )


def _event(name, ref, **params):
    return json.dumps({"type": "event", "event": name, "params": params, "ref": ref})


async def _open(client, **arguments):
    reply = await _socket(client, arguments=arguments)
    mounted = await _socket(client, connection=reply["connection"], frames=[_mount()])
    return reply["connection"], next(f for f in mounted["frames"] if f["type"] == "mount")


async def _eventually(check):
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


class TestDeclaration:
    async def test_tools_and_resource_follow_the_spec(self):
        async with _client(_server(csp={"resourceDomains": ["https://cdn.example"]})) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            contents = (await client.read_resource("ui://djust/show")).contents[0]

        assert tools["show"].meta == {"ui": {"resourceUri": "ui://djust/show"}}
        assert tools["show_socket"].meta["ui"]["visibility"] == ["app"]
        schema = _wire(tools["show"])["inputSchema"]["properties"]
        assert {key: value["type"] for key, value in schema.items()} == {
            "who": "string",
            "start": "integer",
        }
        assert _wire(contents)["mimeType"] == "text/html;profile=mcp-app"
        assert contents.meta["ui"]["csp"] == {"resourceDomains": ["https://cdn.example"]}

    async def test_page_is_self_contained_and_holds_no_data(self):
        async with _client(_server()) as client:
            html = (await client.read_resource("ui://djust/show")).contents[0].text
        assert html.startswith("<!DOCTYPE html>")
        assert "test_mcp_apps.CounterApp" in html
        assert "Hello" not in html
        assert "<script src" not in html and "<link" not in html
        # Four elements: the config, the bridge, the client; nothing inlined closes one early.
        assert html.lower().count("</script") == 3

    def test_inlined_code_cannot_close_its_element(self):
        assert "</script" not in apps._inline_script('a = "</script><!--"').lower()
        assert "</style" not in apps._inline_style('a::after{content:"</STYLE>"}').lower()

    def test_a_view_a_mount_frame_could_not_name_is_refused(self):
        class Local(LiveView):
            template = "<div></div>"

        with pytest.raises(ValueError, match="module level"):
            _server(Local)
        with pytest.raises(TypeError):
            _server(dict)


class TestModelTool:
    async def test_returns_the_rendered_text(self):
        async with _client(_server()) as client:
            result = await client.call_tool("show", {"who": "Ada <b>", "start": 4})
        assert not _is_error(result)
        assert result.content[0].text.split("\n") == ["Hello Ada <b>", "4", "+"]

    async def test_leaves_no_session_or_view_behind(self):
        DISCONNECTED.clear()
        async with _client(_server()) as client:
            await client.call_tool("show", {"who": "gone"})
        assert DISCONNECTED == ["gone"]
        assert not await Session.objects.aexists()

    async def test_bad_arguments_are_refused(self):
        async with _client(_server()) as client:
            assert _is_error(await client.call_tool("show", {"start": "many"}))
            with pytest.raises(RuntimeError):
                await _socket(client, arguments={"start": "many"})


class TestSocket:
    async def test_events_run_on_one_live_view(self):
        async with _client(_server()) as client:
            connection, mount = await _open(client, who="Ada", start=2)
            assert "Hello Ada" in mount["html"]
            first = await _socket(client, connection=connection, frames=[_event("add", 1, by=3)])
            both = await _socket(
                client, connection=connection, frames=[_event("add", 2), _event("add", 3)]
            )
        frame = next(f for f in first["frames"] if f.get("ref") == 1)
        assert [p.get("text") for p in frame["patches"]] == ["5"]
        assert [f["ref"] for f in both["frames"] if f.get("ref")] == [2, 3]
        assert '"7"' in json.dumps(both["frames"])

    async def test_background_work_is_polled_until_it_ends(self):
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            reply = await _socket(client, connection=connection, frames=[_event("later", 1)])
            frames = reply["frames"]
            for _ in range(200):
                if reply["poll"] is None:
                    break
                await asyncio.sleep(0.01)
                reply = await _socket(client, connection=connection)
                frames += reply["frames"]
        assert "finished" in json.dumps(frames)
        # A call that gave up waiting would ask the page to poll.
        assert reply["poll"] is None

    async def test_poll_interval_is_announced(self):
        async with _client(_server(poll_interval=2)) as client:
            reply = await _socket(client)
        assert reply["poll"] == 2000

    async def test_the_page_cannot_choose_the_view_or_its_arguments(self):
        async with _client(_server()) as client:
            opened = await _socket(client, arguments={"who": "Ada"})
            forged = _mount(view="%s.OtherApp" % __name__, params={"who": "Eve"}, url="/admin/")
            reply = await _socket(client, connection=opened["connection"], frames=[forged])
        html = next(f for f in reply["frames"] if f["type"] == "mount")["html"]
        assert "Hello Ada" in html and "other view" not in html

    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "live_redirect_mount", "view": "x", "url": "/"},
            {"type": "mount_batch", "views": []},
            {"type": "url_change", "params": {}},
            {"type": "mount", "target_id": "beside"},
        ],
    )
    async def test_other_messages_are_refused_and_the_view_stays(self, frame):
        async with _client(_server()) as client:
            connection, _ = await _open(client, start=1)
            sent = [json.dumps(frame), _event("add", 1)]
            reply = await _socket(client, connection=connection, frames=sent)
        assert reply["closed"] is None
        assert reply["frames"][-1]["code"] == "mcp_app_unavailable"
        event = next(f for f in reply["frames"] if f.get("ref") == 1)
        assert [p.get("text") for p in event["patches"]] == ["2"]
        assert not [f for f in reply["frames"] if f["type"] == "mount"]

    async def test_a_failed_event_does_not_strand_the_next_reply(self):
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            sent = [_event("missing", 1), _event("add", 2)]
            reply = await _socket(client, connection=connection, frames=sent)
        assert "error" in [f["type"] for f in reply["frames"]]
        assert 2 in [f.get("ref") for f in reply["frames"]]
        assert reply["poll"] is None

    async def test_close_runs_the_views_cleanup(self):
        DISCONNECTED.clear()
        async with _client(_server()) as client:
            connection, _ = await _open(client, who="bye")
            await _socket(client, connection=connection, close=True)
            await _eventually(lambda: DISCONNECTED == ["bye"])
            after = await _socket(client, connection=connection, frames=[_event("add", 1)])
        assert after["closed"] == 1006 and not after["frames"]

    async def test_an_idle_connection_closes_by_itself(self, monkeypatch):
        DISCONNECTED.clear()
        monkeypatch.setattr(apps, "_IDLE_TIMEOUT_S", 0.5)
        async with _client(_server()) as client:
            connection, _ = await _open(client, who="idle")
            await _eventually(lambda: DISCONNECTED == ["idle"])
            reply = await _socket(client, connection=connection)
        assert reply["closed"] == 1006

    async def test_open_views_are_capped(self):
        async with _client(_server(max_connections=1)) as client:
            await _socket(client)
            with pytest.raises(RuntimeError, match="too many open views"):
                await _socket(client)


class TestUsers:
    @staticmethod
    async def _user(name):
        return await get_user_model().objects.acreate_user(username=name, password="x")

    async def test_login_required_view_needs_a_user(self):
        async with _client(_server(MembersApp)) as client:
            result = await client.call_tool("show", {})
        assert _is_error(result) and "signed-in" in result.content[0].text

    async def test_view_runs_as_the_given_user(self):
        user = await self._user("ada")
        async with _client(_server(MembersApp, get_user=lambda context: user)) as client:
            result = await client.call_tool("show", {})
            connection, mount = await _open(client)
            reply = await _socket(client, connection=connection, frames=[_event("click", 1)])
        assert result.content[0].text.startswith("Member ada")
        assert "Member ada" in mount["html"]
        assert next(f for f in reply["frames"] if f.get("ref") == 1)["patches"]

    async def test_a_deactivated_user_is_anonymous_as_on_a_page(self):
        user = await self._user("gone")
        user.is_active = False
        await user.asave()
        async with _client(_server(MembersApp, get_user=lambda context: user)) as client:
            shown = await client.call_tool("show", {})
            reply = await _socket(client)
            mounted = await _socket(client, connection=reply["connection"], frames=[_mount()])
        assert _is_error(shown)
        assert "gone" not in shown.content[0].text
        assert not [frame for frame in mounted["frames"] if frame["type"] == "mount"]
        assert "gone" not in json.dumps(mounted["frames"])

    async def test_a_failing_get_user_does_not_tell_the_client_why(self):
        def get_user(context):
            raise RuntimeError("secret detail")

        async with _client(_server(MembersApp, get_user=get_user)) as client:
            shown = await client.call_tool("show", {})
        assert _is_error(shown)
        assert "could not determine the user" in shown.content[0].text
        assert "secret detail" not in shown.content[0].text

    async def test_another_users_connection_is_unknown(self):
        users = [await self._user("ada"), await self._user("eve")]
        current = {"user": users[0]}
        server = _server(MembersApp, get_user=lambda context: current["user"])
        async with _client(server) as client:
            connection, _ = await _open(client)
            current["user"] = users[1]
            reply = await _socket(client, connection=connection, frames=[_event("click", 1)])
        assert reply["closed"] == 1006 and not reply["frames"]


class TestImages:
    @pytest.fixture
    def static(self, tmp_path, settings):
        from django.contrib.staticfiles import finders

        source, collected = tmp_path / "source", tmp_path / "collected"
        (source / "shop").mkdir(parents=True)
        collected.mkdir()
        (source / "shop" / "logo.png").write_bytes(b"logo")
        (source / "shop" / "notes.py").write_text("secret")
        (source / "shop" / "app.css").write_text(
            "a{background:url(logo.png)} b{background:url('/static/shop/logo.png?v=1#x')}"
            ' i{background:url(https://cdn.example/x.png)} u{background:url("gone.png")}'
        )
        (collected / "logo.0a1b.png").write_bytes(b"hashed")
        (tmp_path / "outside.png").write_bytes(b"outside")
        settings.STATICFILES_DIRS = [str(source)]
        settings.STATIC_ROOT = str(collected)
        settings.STATIC_URL = "/static/"
        finders.get_finder.cache_clear()
        yield
        finders.get_finder.cache_clear()

    LOGO = "data:image/png;base64,bG9nbw=="

    async def test_the_page_of_an_open_view_gets_its_static_files(self, static):
        urls = ["/static/shop/logo.png?v=2", "/static/logo.0a1b.png", "/static/gone.png"]
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            found = await client.call_tool(
                "show_socket", {"connection": connection, "assets": urls}
            )
            nobody = await client.call_tool("show_socket", {"connection": "x", "assets": urls})
        assert json.loads(found.content[0].text)["assets"] == {
            urls[0]: self.LOGO,
            urls[1]: "data:image/png;base64,aGFzaGVk",
            urls[2]: None,
        }
        assert json.loads(nobody.content[0].text)["assets"] == {}

    @pytest.mark.parametrize(
        "url",
        [
            "/static/shop/notes.py",
            "/static/../outside.png",
            "/static/%2e%2e/outside.png",
            "/static//etc/x.png",
            "/static/shop/../../outside.png",
            "/media/x.png",
            "shop/logo.png",
            "https://evil.example/static/shop/logo.png.py",
            "",
        ],
    )
    def test_nothing_else_is_given_out(self, static, url):
        assert _app_assets.data_uri(url) is None

    def test_large_files_and_replies_are_bounded(self, static, monkeypatch):
        urls = ["/static/shop/logo.png", "/static/logo.0a1b.png"]
        monkeypatch.setattr(_app_assets, "MAX_REPLY_BYTES", 40)
        assert list(_app_assets.data_uris(urls)) == urls[:1]
        monkeypatch.setattr(_app_assets, "MAX_FILE_BYTES", 5)
        assert _app_assets.data_uri(urls[1]) is None

    async def test_a_stylesheet_brings_its_images(self, static):
        async with _client(_server(stylesheets=["shop/app.css"])) as client:
            html = (await client.read_resource("ui://djust/show")).contents[0].text
        assert html.count('url("%s")' % self.LOGO) == 2
        assert "url(https://cdn.example/x.png)" in html and 'url("gone.png")' in html


class TestNavigation:
    @pytest.fixture(autouse=True)
    def urls(self, settings):
        settings.ROOT_URLCONF = __name__
        settings.ALLOWED_HOSTS = ["shop.example"]
        settings.DJUST_ALLOW_MISSING_PROTOCOL = False

    @staticmethod
    async def _go(client, connection, how, to, **fields):
        frame = json.dumps({"type": "navigate", "how": how, "to": to, **fields})
        return await _socket(client, connection=connection, frames=[frame])

    @staticmethod
    def _told(reply):
        return [
            {key: value for key, value in frame.items() if key != "type"}
            for frame in reply["frames"]
            if frame["type"] == "mcp_app"
        ]

    async def test_a_link_to_the_same_view_changes_its_url(self):
        async with _client(_server(ListApp, url="/list/")) as client:
            connection, _ = await _open(client, who="Ada")
            patched = await self._go(client, connection, "patch", "?page=2")
            merged = await self._go(client, connection, "patch", "?sort=name")
            linked = await self._go(client, connection, "link", "/list/?page=5")
        assert "page 2" in _texts(patched) and "at /list/?who=Ada&page=2" in _texts(patched)
        assert "at /list/?who=Ada&page=2&sort=name" in _texts(merged)
        # A plain link names the whole query, as on a web page.
        assert "at /list/?page=5" in _texts(linked)

    async def test_the_url_of_a_view_the_project_does_not_route(self):
        async with _client(_server(ListApp)) as client:
            connection, _ = await _open(client)
            reply = await self._go(client, connection, "patch", "?page=2")
        assert "at /?who=&page=2" in _texts(reply)

    async def test_another_view_is_mounted_when_the_app_lists_it(self):
        async with _client(_server(ListApp, url="/list/", views=[DetailApp])) as client:
            connection, _ = await _open(client)
            told = self._told(await self._go(client, connection, "link", "/orders/7/?x=1"))
            view = "%s.DetailApp" % __name__
            assert told == [
                {"do": "mount", "view": view, "url": "/orders/7/", "params": {"x": "1"}}
            ]
            # What the page says it mounts does not count.
            forged = {
                "type": "live_redirect_mount",
                "view": "x",
                "url": "/orders/8/",
                "protocol": PROTOCOL_VERSION,
            }
            mounted = await _socket(client, connection=connection, frames=[json.dumps(forged)])
            assert "order 7" in _texts(mounted)
            again = await _socket(client, connection=connection, frames=[json.dumps(forged)])
            assert again["frames"][-1]["code"] == "mcp_app_unavailable"
            clicked = await _socket(client, connection=connection, frames=[_event("click", 1)])
        assert "1" in _texts(clicked)

    @pytest.mark.parametrize(
        "how, to, url",
        [
            ("link", "/orders/7/", "https://shop.example/orders/7/"),
            ("redirect", "/members/?a=1", "https://shop.example/members/?a=1"),
            ("link", "/nowhere/", "https://shop.example/nowhere/"),
            ("open", "?page=2", "https://shop.example/list/?page=2"),
            ("redirect", "https://other.example/x?y=1", "https://other.example/x?y=1"),
            ("link", "//other.example/x", "https://other.example/x"),
            ("patch", "\\\\other.example/x", "https://other.example/x"),
        ],
    )
    async def test_everything_else_opens_outside_the_chat(self, how, to, url):
        async with _client(_server(ListApp, url="/list/")) as client:
            connection, _ = await _open(client)
            reply = await self._go(client, connection, how, to)
        assert self._told(reply) == [{"do": "open", "url": url}]

    async def test_a_target_that_is_no_page_is_ignored(self):
        async with _client(_server(ListApp, url="/list/")) as client:
            connection, _ = await _open(client)
            for to in ("javascript:alert(1)", "data:text/html,x", "http://[x"):
                assert not (await self._go(client, connection, "link", to))["frames"]

    async def test_a_view_can_navigate(self):
        async with _client(_server(ListApp, url="/list/")) as client:
            connection, _ = await _open(client, who="Ada")
            await _socket(client, connection=connection, frames=[_event("later", 1)])
            reply = await self._go(client, connection, "patch", "?sort=x")
            assert "at /list/?page=9&sort=x" in _texts(reply)
            left = await _socket(
                client, connection=connection, frames=[_event("leave", 2, to="/orders/7/")]
            )
        assert '"live_redirect"' in json.dumps(left["frames"])

    async def test_a_moved_view_is_where_the_page_was(self):
        options = {"url": "/list/", "views": [DetailApp]}
        async with _client(_server(ListApp, **options)) as one:
            async with _client(_server(ListApp, **options)) as two:
                connection, _ = await _open(one, who="Ada")
                await self._go(one, connection, "patch", "?page=2")
                moved = await self._go(two, connection, "patch", "?sort=x")
                assert "at /list/?who=Ada&page=2&sort=x" in _texts(moved)
                await self._go(two, connection, "link", "/orders/7/")
                mount = _mount(type="live_redirect_mount")
                await _socket(two, connection=connection, frames=[mount])
                await _socket(two, connection=connection, frames=[_event("click", 1)])
                back = await _socket(one, connection=connection, frames=[_event("click", 2)])
        assert "order 7" in _texts(back) and "2" in _texts(back)

    async def test_a_listed_view_checks_its_user(self):
        async with _client(_server(ListApp, views=[DetailApp, MembersApp])) as client:
            connection, _ = await _open(client)
            urlpatterns.append(path("private/", MembersApp.as_view()))
            try:
                clear_url_caches()
                await self._go(client, connection, "link", "/private/")
                mount = _mount(type="live_redirect_mount")
                reply = await _socket(client, connection=connection, frames=[mount])
            finally:
                urlpatterns.pop()
                clear_url_caches()
        assert not [frame for frame in reply["frames"] if frame["type"] == "mount"]
        assert "Member" not in json.dumps(reply["frames"])
        # The login page opens outside, and the page returns to the first view.
        assert self._told(reply) == [{"do": "open", "url": "https://shop.example/accounts/login/"}]
        assert "navigate" not in json.dumps(reply["frames"])
        assert reply["closed"] == 1006


class TestActions:
    ACTIONS = ("ship", "fail", "staff_only", "slow")

    @pytest.fixture(autouse=True)
    def quick(self, monkeypatch):
        monkeypatch.setattr(_app_actions, "ANSWER_WAIT_S", 3.0)
        monkeypatch.setattr(_app_actions, "SHOWN_WAIT_S", 0.3)

    def _app(self, view=OrdersApp, **options):
        return _server(view, actions=self.ACTIONS, **options)

    @staticmethod
    async def _show(client, **arguments):
        """The model shows the view, and its page opens. Returns the view's two ids."""
        result = await client.call_tool("show", arguments)
        view_id = result.content[0].text.split("\n")[0].removeprefix("View id: ")
        connection, _ = await _open(client, **arguments)
        frame = json.dumps({"type": "view_id", "id": view_id})
        await _socket(client, connection=connection, frames=[frame])
        return view_id, connection

    @staticmethod
    async def _act(client, action, view_id, **arguments):
        result = await client.call_tool("show_" + action, {"view_id": view_id, **arguments})
        return result.content[0].text

    @staticmethod
    async def _told(client, connection, do):
        for _ in range(40):
            reply = await _socket(client, connection=connection, wait=100)
            for frame in reply["frames"]:
                if frame["type"] == "mcp_app" and frame["do"] == do:
                    return frame
        raise AssertionError("the page was not told: " + do)

    @staticmethod
    async def _answer(client, connection, request_id, approved, **fields):
        frame = {"type": "action_answer", "id": request_id, "approved": approved, **fields}
        return await _socket(client, connection=connection, frames=[json.dumps(frame)])

    async def _asked(self, client, connection, action, view_id, **arguments):
        """The model's call in progress, and the request its page got."""
        waiting = asyncio.create_task(_socket(client, connection=connection, wait=2000))
        await asyncio.sleep(0.1)
        call = asyncio.create_task(self._act(client, action, view_id, **arguments))
        frames = (await waiting)["frames"]
        return call, next(f for f in frames if f.get("do") == "ask")

    async def test_the_tools(self):
        async with _client(self._app()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == {"show", "show_socket", *("show_" + a for a in self.ACTIONS)}
        ship = json.loads(tools["show_ship"].model_dump_json(by_alias=True))
        assert ship["description"].startswith("Mark an order shipped.")
        assert set(ship["inputSchema"]["required"]) == {"view_id", "order"}
        assert ship["inputSchema"]["properties"]["order"]["type"] == "integer"
        assert ship["annotations"]["destructiveHint"] is True

    async def test_it_runs_once_the_user_approves(self, caplog):
        caplog.set_level("INFO", "djust.mcp.apps")
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client, who="Ada")
            call, asked = await self._asked(
                client, connection, "ship", view_id, order=7, note="<b>x</b>"
            )
            assert asked["title"] == "Mark an order shipped"
            assert asked["params"] == [["order", "7"], ["note", "<b>x</b>"]]
            assert not call.done()
            # What the page adds to its answer does not count.
            reply = await self._answer(
                client, connection, asked["id"], True, params={"order": 8}, event="not_offered"
            )
            assert "shipped 7" in json.dumps(reply["frames"])
            settled = next(f for f in reply["frames"] if f.get("do") == "settled")
            assert settled["ran"] and not settled["late"]
            shown = {"type": "action_shown", "id": asked["id"], "text": "Ada shipped 7"}
            await _socket(client, connection=connection, frames=[json.dumps(shown)])
            text = await call
            assert "approved it, and it was done" in text and text.endswith("Ada shipped 7")
            # The same answer again does not run it again.
            again = await self._answer(client, connection, asked["id"], True)
            assert not [frame for frame in again["frames"] if frame["type"] == "render"]
        assert "MCP App action ship approved" in caplog.text and "<b>" not in caplog.text

    @pytest.mark.parametrize("approved", [False, None, "true", 1])
    async def test_anything_but_a_yes_runs_nothing(self, approved):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            call, asked = await self._asked(client, connection, "ship", view_id, order=7)
            reply = await self._answer(client, connection, asked["id"], approved)
            assert "declined" in await call
            assert not [frame for frame in reply["frames"] if frame["type"] == "render"]

    async def test_a_client_that_runs_one_call_at_a_time(self, monkeypatch):
        monkeypatch.setattr(_app_actions, "ANSWER_WAIT_S", 1000.0)  # none may wait for it
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            first = await self._act(client, "ship", view_id, order=7)
            second = await self._act(client, "ship", view_id, order=7)
            other = await self._act(client, "ship", view_id, order=8)
            assert "not answered yet" in first and first == second
            assert "Another request waits" in other
            reply = await _socket(client, connection=connection, frames=[])
            (asked,) = [f for f in reply["frames"] if f.get("do") == "ask"]
            reply = await self._answer(client, connection, asked["id"], True)
            assert next(f for f in reply["frames"] if f.get("do") == "settled")["late"]
            assert "it was done" in await self._act(client, "ship", view_id, order=7)
            # Told once; from then on it is a new request.
            assert "not answered yet" in await self._act(client, "ship", view_id, order=7)

    async def test_failures_reach_the_model_without_details(self):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            for action in ("fail", "staff_only"):
                call, asked = await self._asked(client, connection, action, view_id)
                reply = await self._answer(client, connection, asked["id"], True)
                text = await call
                assert "approved it, but it failed" in text, action
                assert "secret detail" not in text
                assert "by staff" not in json.dumps(reply["frames"])

    async def test_a_slow_action(self):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            call, asked = await self._asked(client, connection, "slow", view_id)
            await self._answer(client, connection, asked["id"], True)
            assert "it was done" in await call

    async def test_arguments_are_validated_before_the_user_is_asked(self):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            result = await client.call_tool("show_ship", {"view_id": view_id, "order": "many"})
            assert _is_error(result)
            assert not (await _socket(client, connection=connection, frames=[]))["frames"]

    async def test_only_the_view_s_own_user_is_asked(self):
        users = {"now": None}
        for name in ("ada", "bob"):
            users[name] = await sync_to_async(get_user_model().objects.create_user)(name)
        users["now"] = users["ada"]
        app = self._app(get_user=lambda context: users["now"])
        async with _client(app) as client:
            view_id, connection = await self._show(client)
            users["now"] = users["bob"]
            assert "not open" in await self._act(client, "ship", view_id, order=7)
            # Nor can Bob's page take the id over.
            await self._relink(client, view_id)
            assert "not open" in await self._act(client, "ship", view_id, order=7)
            users["now"] = users["ada"]
            assert "not answered" in await self._act(client, "ship", view_id, order=7)
            for wrong in (connection, "", "x" * 22, "../" + view_id):
                assert "not open" in await self._act(client, "ship", wrong, order=7)

    @staticmethod
    async def _relink(client, view_id):
        connection, _ = await _open(client)
        frame = json.dumps({"type": "view_id", "id": view_id})
        await _socket(client, connection=connection, frames=[frame])
        return connection

    async def test_a_page_that_opens_again_keeps_the_id(self):
        async with _client(self._app()) as client:
            view_id, old = await self._show(client)
            new = await self._relink(client, view_id)
            await _socket(client, connection=old, close=True)
            await self._act(client, "ship", view_id, order=7)
            assert await self._told(client, new, "ask")
            await _socket(client, connection=new, close=True)
            assert "not open" in await self._act(client, "ship", view_id, order=7)

    async def test_a_page_closed_meanwhile(self):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            call, _ = await self._asked(client, connection, "ship", view_id, order=7)
            await _socket(client, connection=connection, close=True)
            assert "Nothing was done" in await call

    async def test_too_late(self, monkeypatch):
        async with _client(self._app()) as client:
            view_id, connection = await self._show(client)
            await self._act(client, "ship", view_id, order=7)
            asked = await self._told(client, connection, "ask")
            monkeypatch.setattr(_app_actions, "REQUEST_TTL_S", 0)
            reply = await self._answer(client, connection, asked["id"], True)
            assert "in time" in next(f for f in reply["frames"] if f.get("do") == "settled")["text"]
            assert not [frame for frame in reply["frames"] if frame["type"] == "render"]

    async def test_not_after_the_page_moved_to_another_view(self, settings):
        settings.ROOT_URLCONF = __name__
        async with _client(self._app(views=[DetailApp])) as client:
            view_id, connection = await self._show(client)
            await self._act(client, "ship", view_id, order=7)
            asked = await self._told(client, connection, "ask")
            go = json.dumps({"type": "navigate", "how": "link", "to": "/orders/7/"})
            await _socket(client, connection=connection, frames=[go])
            await _socket(
                client, connection=connection, frames=[_mount(type="live_redirect_mount")]
            )
            await self._answer(client, connection, asked["id"], True)
            assert "another view" in await self._act(client, "ship", view_id, order=7)

    async def test_a_view_held_by_another_process(self):
        async with _client(self._app()) as one, _client(self._app()) as two:
            view_id, connection = await self._show(one)
            # No shared channel layer here: the view moves to the caller.
            assert "not answered" in await self._act(two, "ship", view_id, order=7)
            asked = await self._told(two, connection, "ask")
            # Asked in a process that is gone: nothing runs.
            reply = await self._answer(one, connection, asked["id"], True)
            assert "shipped 7" not in json.dumps(reply["frames"])
            assert next(f for f in reply["frames"] if f.get("do") == "settled")

    async def test_wrong_options(self):
        for name in ("no_handler", "missing", "__init__"):
            with pytest.raises(ValueError, match="no @event_handler"):
                _server(OrdersApp, actions=[name])
        with pytest.raises(ValueError, match="live_updates"):
            _server(OrdersApp, actions=["ship"], live_updates=False)

    async def test_without_actions_nothing_changes(self):
        async with _client(_server(OrdersApp)) as client:
            result = await client.call_tool("show", {})
            assert "View id" not in result.content[0].text
            connection, _ = await _open(client)
            for kind in ("action_answer", "view_id", "action_shown"):
                frame = json.dumps({"type": kind, "id": "x" * 22})
                reply = await _socket(client, connection=connection, frames=[frame])
                assert reply["frames"][-1]["code"] == "mcp_app_unavailable"


class TestUploads:
    REF = uuid.UUID(int=7)

    def _register(self, size, name="a.txt"):
        return json.dumps(
            {
                "type": "upload_register",
                "upload_name": "papers",
                "ref": str(self.REF),
                "client_name": name,
                "client_type": "text/plain",
                "client_size": size,
            }
        )

    @staticmethod
    def _binary(data):
        return json.dumps({"type": "upload_frame", "data": base64.b64encode(data).decode()})

    def _chunk(self, index, data):
        return self._binary(b"\x01" + self.REF.bytes + index.to_bytes(4, "big") + data)

    def _end(self):
        return self._binary(b"\x02" + self.REF.bytes)

    @staticmethod
    def _progress(reply):
        return [f["status"] for f in reply["frames"] if f["type"] == "upload_progress"]

    async def test_a_file_arrives_and_its_hook_renders(self):
        async with _client(_server(FilesApp)) as client:
            connection, _ = await _open(client)
            one = await _socket(
                client,
                connection=connection,
                frames=[self._register(120_000), self._chunk(0, b"x" * 60_000)],
            )
            assert "upload_registered" in [frame["type"] for frame in one["frames"]]
            two = await _socket(
                client, connection=connection, frames=[self._chunk(1, b"y" * 60_000), self._end()]
            )
        assert self._progress(two)[-1] == "complete"
        assert "a.txt:120000" in " ".join(_texts(two))
        # Nothing is left to wait for, also for frames that got no answer.
        assert two["poll"] is None

    async def test_a_chunk_without_an_answer_ends_its_call(self):
        async with _client(_server(FilesApp)) as client:
            connection, _ = await _open(client)
            await _socket(client, connection=connection, frames=[self._register(100_000)])
            reply = await _socket(client, connection=connection, frames=[self._chunk(0, b"x")])
        assert reply["poll"] is None

    async def test_the_slot_s_rules_hold(self):
        async with _client(_server(FilesApp)) as client:
            connection, _ = await _open(client)
            for size, name in ((10, "a.exe"), (300_000, "a.txt")):
                reply = await _socket(
                    client, connection=connection, frames=[self._register(size, name)]
                )
                assert "upload_registered" not in [frame["type"] for frame in reply["frames"]]
                assert reply["frames"]

    async def test_only_upload_frames_may_be_binary(self):
        msgpack = pytest.importorskip("msgpack")
        mount = msgpack.packb(
            {"type": "mount", "view": "%s.MembersApp" % __name__, "protocol": PROTOCOL_VERSION}
        )
        async with _client(_server(FilesApp)) as client:
            connection, _ = await _open(client)
            frames = [self._binary(data) for data in (mount, b"\x01short", b"")]
            frames.append('{"type": "upload_frame", "data": "no base64!"}')
            frames.append('{"type": "upload_frame", "data": 5}')
            reply = await _socket(client, connection=connection, frames=frames)
        assert [f.get("code") for f in reply["frames"]] == ["mcp_app_unavailable"] * 5

    async def test_an_upload_does_not_survive_a_move_but_the_page_hears_it(self):
        async with _client(_server(FilesApp)) as one, _client(_server(FilesApp)) as two:
            connection, _ = await _open(one)
            await _socket(
                one,
                connection=connection,
                frames=[self._register(120_000), self._chunk(0, b"x" * 60_000)],
            )
            reply = await _socket(
                two, connection=connection, frames=[self._chunk(1, b"y" * 60_000), self._end()]
            )
            clicked = await _socket(two, connection=connection, frames=[_event("click", 1)])
        assert self._progress(reply)[0] == "error"
        assert "a.txt" not in json.dumps(reply["frames"])
        assert "1" in _texts(clicked)


class TestLiveUpdates:
    async def test_a_waiting_call_answers_with_the_update(self):
        async with _client(_server(live_updates=True)) as client:
            connection, _ = await _open(client)
            waiting = asyncio.create_task(_socket(client, connection=connection, wait=20000))
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await apush_to_view("%s.CounterApp" % __name__, state={"note": "pushed"})
            reply = await asyncio.wait_for(waiting, 15)
        assert reply["ended"] == "frames" and "pushed" in _texts(reply)
        assert reply["wait"] is True

    async def test_ticks_arrive_without_an_option(self):
        async with _client(_server(ClockApp)) as client:
            connection, _ = await _open(client)
            first = await _socket(client, connection=connection, wait=20000)
            second = await _socket(client, connection=connection, wait=20000)
        assert first["wait"] and first["ended"] == second["ended"] == "frames"
        assert int(_texts(second)[-1]) > int(_texts(first)[0])

    async def test_no_call_waits_before_the_first_render(self):
        async with _client(_server(ClockApp)) as client:
            opened = await _socket(client)
            mounted = await _socket(client, connection=opened["connection"], frames=[_mount()])
        assert (opened["wait"], mounted["wait"]) == (False, True)

    async def test_a_quiet_view_asks_for_nothing(self):
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            reply = await _socket(client, connection=connection, frames=[_event("add", 1)])
        assert reply["wait"] is False and reply["poll"] is None

    async def test_an_event_is_answered_while_a_call_waits(self):
        async with _client(_server(live_updates=True)) as client:
            connection, _ = await _open(client)
            waiting = asyncio.create_task(_socket(client, connection=connection, wait=20000))
            await asyncio.sleep(0.1)
            event = await asyncio.wait_for(
                _socket(client, connection=connection, frames=[_event("add", 1)]), 15
            )
            waited = await asyncio.wait_for(waiting, 15)
        assert waited["ended"] == "call"
        assert "1" in _texts(event) + _texts(waited)
        assert event["first"] != waited["first"] or not waited["frames"]

    async def test_a_wait_ends_on_time_and_when_the_view_closes(self):
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            reply = await _socket(client, connection=connection, wait=50)
            assert reply["ended"] == "timeout" and not reply["frames"]
            waiting = asyncio.create_task(_socket(client, connection=connection, wait=20000))
            await asyncio.sleep(0.1)
            await _socket(client, connection=connection, close=True)
            assert (await asyncio.wait_for(waiting, 15))["closed"] is not None

    async def test_frames_of_a_lost_reply_are_sent_again(self):
        async with _client(_server()) as client:
            connection, _ = await _open(client)
            lost = await _socket(client, connection=connection, frames=[_event("add", 1)])
            again = await _socket(
                client, connection=connection, seen=[lost["epoch"], lost["first"]], resend=True
            )
            assert (again["first"], again["frames"]) == (lost["first"], lost["frames"])
            have = [again["epoch"], again["first"] + len(again["frames"])]
            after = await _socket(client, connection=connection, seen=have, resend=True)
        assert not after["frames"] and after["first"] == have[1]


def _texts(reply):
    """Every text a reply's patches and recovered pages put on the page."""
    found = []
    for frame in reply["frames"]:
        for patch in frame.get("patches") or []:
            found.append(patch.get("text") or (patch.get("node") or {}).get("text"))
        found += apps._html_text(frame.get("html") or "").split("\n")
    return [text for text in found if text]


class TestSeveralProcesses:
    """Two servers with nothing in common but the database play two processes.

    ``shared`` gives them a channel layer that reaches both, as Redis does;
    without it a call for a view held elsewhere moves the view.
    """

    @pytest.fixture(params=["shared", "none"])
    def layer(self, request, monkeypatch):
        from channels.layers import channel_layers, get_channel_layer

        channel_layers.backends.clear()  # its queues belong to one event loop
        if request.param == "shared":
            monkeypatch.setattr(_app_sessions, "_shared_layer", get_channel_layer)
        yield request.param
        channel_layers.backends.clear()

    @pytest.fixture
    def moves(self, monkeypatch):
        """How many times a view moved to another process."""
        moved = []
        take_over = apps._App._take_over

        async def counted(app, *args):
            moved.append(app)
            return await take_over(app, *args)

        monkeypatch.setattr(apps._App, "_take_over", counted)
        return moved

    async def test_every_event_counts_whichever_process_gets_it(self, layer, moves):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one, who="Ada", start=0)
            for ref, client in enumerate([one, two, one, two, two, one], start=1):
                reply = await _socket(client, connection=connection, frames=[_event("add", ref)])
                assert reply["closed"] is None
                assert str(ref) in _texts(reply)
                assert ref in [frame.get("ref") for frame in reply["frames"]]
        assert len(moves) == (0 if layer == "shared" else 4)

    async def test_a_moved_view_sends_the_page_a_whole_render_first(self):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one, who="Ada", start=1)
            await _socket(one, connection=connection, frames=[_event("add", 1)])
            reply = await _socket(two, connection=connection, frames=[_event("add", 2)])
        recovery, event = [f for f in reply["frames"] if f["type"] != "pong"][:2]
        assert recovery["type"] == "html_recovery"
        assert "Hello Ada" in recovery["html"] and ">2<" in recovery["html"]
        assert event["ref"] == 2 and event["version"] == recovery["version"] + 1

    async def test_the_first_mount_may_reach_another_process(self, layer):
        async with _client(_server()) as one, _client(_server()) as two:
            opened = await _socket(one, arguments={"who": "Ada"})
            reply = await _socket(two, connection=opened["connection"], frames=[_mount()])
        assert [f["type"] for f in reply["frames"]][0] == "mount"
        assert "Hello Ada" in reply["frames"][0]["html"]

    @pytest.mark.parametrize("layer", ["shared"], indirect=True)
    async def test_background_work_is_collected_through_the_other_process(self, layer, moves):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one)
            reply = await _socket(one, connection=connection, frames=[_event("slow", 1)])
            texts = _texts(reply)
            for _ in range(200):
                if reply["poll"] is None:
                    break
                await asyncio.sleep(0.02)
                reply = await _socket(two, connection=connection)
                texts += _texts(reply)
        assert "slow work done" in texts and not moves

    async def test_a_view_outlives_its_process(self, layer, monkeypatch):
        monkeypatch.setattr(_app_sessions, "ACCEPT_TIMEOUT_S", 0.2)
        async with _client(_server()) as one:
            connection, _ = await _open(one, who="Ada", start=5)
            await _socket(one, connection=connection, frames=[_event("add", 1)])
        for held in _HELD:
            held.on_call = None  # killed: it answers nothing
        async with _client(_server()) as two:
            reply = await _socket(two, connection=connection, frames=[_event("add", 2)])
        assert "7" in _texts(reply)

    async def test_closed_in_one_process_is_closed_in_all(self, layer):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one)
            closed = await _socket(two, connection=connection, close=True)
            assert closed["closed"] == 1000
            for client in (one, two):
                after = await _socket(client, connection=connection, frames=[_event("add", 1)])
                assert after["closed"] == 1006 and not after["frames"]
            await _eventually(lambda: not apps._closing)
        assert not await Session.objects.aexists()

    async def test_an_idle_copy_does_not_close_the_view_that_moved(self, monkeypatch):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one)
            await _socket(two, connection=connection, frames=[_event("add", 1)])
            copies = [c for c in _HELD if c.closed is None]
            holder = (await _record(connection)).holder
            idle = next(c for c in copies if c.channel != holder)
            idle.last_used -= apps._IDLE_TIMEOUT_S + 1
            await _socket(one)  # any new view makes the process look for idle ones
            await _eventually(lambda: idle.closed is not None and not apps._closing)
            reply = await _socket(two, connection=connection, frames=[_event("add", 2)])
        assert "2" in _texts(reply)

    async def test_users_are_checked_by_the_process_that_gets_the_call(self, layer):
        users = [await TestUsers._user("ada"), await TestUsers._user("eve")]
        servers = [_server(MembersApp, get_user=lambda context, u=user: u) for user in users]
        async with _client(servers[0]) as ada, _client(servers[1]) as eve:
            connection, _ = await _open(ada)
            for payload in ({"frames": [_event("click", 1)]}, {"close": True}):
                reply = await _socket(eve, connection=connection, **payload)
                assert reply["closed"] == 1006 and not reply["frames"]
            reply = await _socket(ada, connection=connection, frames=[_event("click", 1)])
        assert "1" in _texts(reply)

    async def test_a_deactivated_user_loses_the_view_everywhere(self, layer):
        user = await TestUsers._user("ada")
        servers = [_server(MembersApp, get_user=lambda context: user) for _ in range(2)]
        async with _client(servers[0]) as one, _client(servers[1]) as two:
            connection, _ = await _open(one)
            await get_user_model().objects.filter(pk=user.pk).aupdate(is_active=False)
            replies = [
                await _socket(client, connection=connection, frames=[_event("click", 1)])
                for client in (two, one)
            ]
        assert "1" not in _texts(replies[0]) + _texts(replies[1])
        assert replies[0]["closed"] is not None

    async def test_a_connection_belongs_to_one_app(self):
        async with _client(_server()) as one, _client(_server(OtherApp)) as two:
            connection, _ = await _open(one)
            reply = await _socket(two, connection=connection)
        assert reply["closed"] == 1006

    async def test_the_page_is_never_given_a_session_key(self):
        async with _client(_server()) as client:
            connection, mount = await _open(client)
            keys = [session.session_key async for session in Session.objects.all()]
        assert len(keys) == 2
        assert not [key for key in keys if key in connection or key in json.dumps(mount)]

    @pytest.mark.parametrize("layer", ["shared"], indirect=True)
    async def test_a_call_waits_for_updates_in_another_process(self, layer, moves):
        servers = [_server(live_updates=True) for _ in range(2)]
        async with _client(servers[0]) as one, _client(servers[1]) as two:
            connection, _ = await _open(one)
            waiting = asyncio.create_task(_socket(two, connection=connection, wait=20000))
            await asyncio.sleep(0.2)
            # Both processes answer an event meanwhile, also the one that waits.
            for ref, client in enumerate([two, one], start=1):
                event = _socket(client, connection=connection, frames=[_event("add", ref)])
                assert str(ref) in _texts(await asyncio.wait_for(event, 15))
            assert (await asyncio.wait_for(waiting, 15))["ended"] == "call"
            waiting = asyncio.create_task(_socket(two, connection=connection, wait=20000))
            await asyncio.sleep(0.2)
            await apush_to_view("%s.CounterApp" % __name__, state={"note": "pushed"})
            assert "pushed" in _texts(await asyncio.wait_for(waiting, 15))
        assert not moves

    async def test_a_moved_view_starts_a_new_epoch(self):
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one)
            before = await _socket(one, connection=connection, frames=[_event("add", 1)])
            moved = await _socket(two, connection=connection, seen=[0, 99])
        assert before["epoch"] == 0 and before["first"] > 0
        assert moved["epoch"] == 1 and moved["first"] == 0 and moved["frames"]

    async def test_a_call_the_holder_took_is_not_run_again(self, monkeypatch, moves):
        """An answer that never comes fails the call: the event may have run."""
        from channels.layers import channel_layers, get_channel_layer

        channel_layers.backends.clear()
        monkeypatch.setattr(_app_sessions, "_shared_layer", get_channel_layer)
        monkeypatch.setattr(_app_sessions, "ANSWER_TIMEOUT_S", 0.2)

        async def accept_only(call, **fields):
            if not fields:
                await answer(call)

        answer = apps.answer
        async with _client(_server()) as one, _client(_server()) as two:
            connection, _ = await _open(one)
            monkeypatch.setattr(apps, "answer", accept_only)
            with pytest.raises(RuntimeError):
                await _socket(two, connection=connection, frames=[_event("add", 1)])
        assert not moves


_HELD = []


@pytest.fixture(autouse=True)
def _held(monkeypatch):
    """The connections the test opened, in every "process"."""
    _HELD.clear()
    keep = apps._App._keep

    def kept(app, key, connection):
        _HELD.append(connection)
        keep(app, key, connection)

    monkeypatch.setattr(apps._App, "_keep", kept)


async def _record(connection):
    scope = "show_socket:%s.CounterApp" % __name__
    return await sync_to_async(_app_sessions.AppRecord.load_record)(scope, connection)
