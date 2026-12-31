"""A LiveView served as an MCP App (``djust.mcp.apps``), over a real MCP client session."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp")

from django.contrib.auth import get_user_model  # noqa: E402
from django.contrib.sessions.models import Session  # noqa: E402

from djust import LiveView, state  # noqa: E402
from djust._internal.transport.protocol import PROTOCOL_VERSION  # noqa: E402
from djust.decorators import event_handler  # noqa: E402
from djust.mcp import apps  # noqa: E402
from djust.mcp._sdk import load_sdk  # noqa: E402
from djust.mcp.apps import add_live_view  # noqa: E402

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

    def disconnected(self):
        DISCONNECTED.append(self.who)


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
