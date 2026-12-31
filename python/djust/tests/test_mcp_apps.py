"""A LiveView served as an MCP App (``djust.mcp.apps``), over a real MCP client session."""

import asyncio
import base64
import json
import struct
import uuid
from contextlib import asynccontextmanager
from typing import List

import pytest

pytest.importorskip("mcp")

from django.contrib.auth import get_user_model  # noqa: E402
from django.contrib.sessions.models import Session  # noqa: E402
from django.test import override_settings  # noqa: E402
from pydantic import AnyUrl  # noqa: E402

from djust import LiveView, state  # noqa: E402
from djust._protocol import PROTOCOL_VERSION  # noqa: E402
from djust.decorators import event_handler  # noqa: E402
from djust.live_tasks import LiveTaskMixin, live_task  # noqa: E402
from djust.uploads import UploadMixin  # noqa: E402
from djust.mcp import apps  # noqa: E402
from djust.mcp._sdk import load_sdk  # noqa: E402
from djust.mcp.apps import (  # noqa: E402
    add_live_view,
    agent_action,
    get_audit_log,
    push_mcp_context,
    send_mcp_message,
)
from djust.state_store import (  # noqa: E402
    DatabaseViewStateStore,
    SealedSessionViewStateStore,
    generate_key,
)

try:
    from mcp import Client  # version 2 of the mcp package
except ImportError:
    Client = None

pytestmark = pytest.mark.django_db(transaction=True)

DISCONNECTED: List[str] = []


class CounterApp(LiveView):
    template = """<div dj-root><h1>Hello {{ who }}</h1><style>.x{}</style>
      <p id="n">{{ count }}</p><p>{{ note }}</p><p id="tab">{{ tab }}</p>
      <button dj-click="add">+</button></div>"""

    who = state("")
    count = state(0)
    note = state("")
    tab = state("main")

    def mount(self, request, who: str = "you", start: int = 0, **kwargs):
        self.who = who
        self.count = start

    def handle_params(self, params, uri):
        if "tab" in params:
            self.tab = str(params["tab"])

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


class ThirdApp(LiveView):
    template = "<div dj-root>third forbidden view</div>"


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


class TickingApp(LiveView):
    tick_every = 0.08
    template = "<div dj-root><span id='ticks'>{{ ticks }}</span></div>"
    ticks = state(0)

    def handle_tick(self):
        self.ticks += 1


class TaskPushApp(LiveTaskMixin, LiveView):
    template = "<div dj-root><span id='status'>{{ status }}</span></div>"
    status = state("idle")

    @live_task
    def run_job(self, **kwargs):
        return "done"


class TaggedListApp(LiveView):
    template = "<div dj-root><ul>{% for t in tags %}<li>{{ t }}</li>{% endfor %}</ul></div>"
    tags = state(default_factory=list)

    def mount(self, request, tags: List[str] = None, **kwargs):  # type: ignore[assignment]
        self.tags = []

    def handle_params(self, params, uri):
        raw = params.get("tags", [])
        self.tags = raw if isinstance(raw, list) else ([raw] if raw else [])


class AssetApp(LiveView):
    template = (
        '<div dj-root><link rel="stylesheet" href="/static/mcp_assets/extra.css">'
        '<img id="logo" src="/static/mcp_assets/logo.png">'
        '<img id="secret" src="/static/../secret.py">'
        '<img id="big" src="/static/mcp_assets/huge.png"></div>'
    )


class UploadApp(UploadMixin, LiveView):
    template = "<div dj-root><p id='uploaded'>{{ uploaded_text }}</p></div>"
    uploaded_text = state("")

    def mount(self, request, **kwargs):
        self.allow_upload("doc", accept=".txt", max_file_size=4096)

    @event_handler()
    def save_upload(self):
        chunks = []
        for entry in self.consume_uploaded_entries("doc"):
            chunks.append(entry.data.decode("utf-8"))
        self.uploaded_text = "|".join(chunks)


class AgentControlledApp(LiveView):
    template = (
        "<div dj-root><p id='filter'>{{ status_filter }}</p>"
        "<p id='count'>{{ count }}</p><p id='deleted'>{{ deleted }}</p></div>"
    )
    mcp_context_fields = ("status_filter", "count")

    status_filter = state("open")
    count = state(1)
    deleted = state(False)

    @agent_action(scope="click", description="Change the active order filter.")
    @event_handler()
    def set_filter(self, value: str = "open"):
        self.status_filter = value

    @agent_action(scope="click", destructive=True, description="Delete all records.")
    @event_handler()
    def wipe_all(self):
        self.deleted = True

    @event_handler()
    def internal_only(self):
        self.count += 100

    @event_handler()
    def notify_chat(self):
        push_mcp_context(self, {"custom": "snapshot", "count": self.count})
        send_mcp_message(self, "Order summary ready")


def _server(view=CounterApp, **options):
    server = load_sdk().Server("test")
    options = {"name": "show", "description": "Show it.", **options}
    add_live_view(server, view, **options)
    return server


@asynccontextmanager
async def _client(server, *, message_handler=None):
    if Client is not None:
        kwargs = {"message_handler": message_handler} if message_handler is not None else {}
        async with Client(server, **kwargs) as client:
            yield client
        return
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(
        server._mcp_server, message_handler=message_handler
    ) as client:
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
        # Three script elements: the config, the bridge, the client; nothing inlined closes early.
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
        assert result.content[0].text.split("\n") == ["Hello Ada <b>", "4", "main", "+"]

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

    async def test_list_mount_arguments_are_supported(self):
        async with _client(_server(TaggedListApp)) as client:
            result = await client.call_tool("show", {"tags": ["urgent", "vip"]})
        assert not _is_error(result)
        assert "urgent" in result.content[0].text
        assert "vip" in result.content[0].text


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


class TestPushAndStreaming:
    def test_push_auto_detects_tick_and_live_task_views(self):
        assert apps._view_supports_push(TickingApp) is True
        assert apps._view_supports_push(TaskPushApp) is True
        assert apps._view_supports_push(CounterApp) is False

    async def test_resource_subscription_receives_tick_updates_without_polling(self):
        server = _server(TickingApp)
        if Client is not None:
            # MCP Python SDK v2 uses `client.listen(resource_subscriptions=[...])`
            # over the server's `subscriptions/listen` bus.
            async with _client(server) as client:
                connection, mount = await _open(client)
                assert "0" in mount["html"]
                stream_uri = "ui://djust/show/stream/%s" % connection
                received = []
                try:
                    async with client.listen(resource_subscriptions=[stream_uri]) as sub:

                        async def _read_first():
                            async for ev in sub:
                                received.append(ev)
                                break

                        await asyncio.wait_for(_read_first(), timeout=5.0)
                    assert received
                    stream_res = await client.read_resource(stream_uri)
                    payload = json.loads(stream_res.contents[0].text)
                    assert payload["frames"]
                    assert any(
                        '"1"' in raw or '"2"' in raw or '"3"' in raw for raw in payload["frames"]
                    )
                finally:
                    await _socket(client, connection=connection, close=True)
            return

        notifications = []

        async def on_message(msg):
            notifications.append(msg)

        async with _client(server, message_handler=on_message) as client:
            connection, mount = await _open(client)
            assert "0" in mount["html"]
            stream_uri = AnyUrl("ui://djust/show/stream/%s" % connection)
            await client.subscribe_resource(stream_uri)
            try:
                await _eventually(lambda: len(notifications) > 0)
                stream_res = await client.read_resource(stream_uri)
                payload = json.loads(stream_res.contents[0].text)
                assert payload["frames"]
                assert any(
                    '"1"' in raw or '"2"' in raw or '"3"' in raw for raw in payload["frames"]
                )
            finally:
                await client.unsubscribe_resource(stream_uri)
                await _socket(client, connection=connection, close=True)

    async def test_wait_ms_delivers_unsolicited_push_immediately_without_polling(self):
        server = _server(TickingApp)
        async with _client(server) as client:
            opened = await _socket(client)
            assert opened["push"] is True
            connection = opened["connection"]
            await _socket(client, connection=connection, frames=[_mount()])
            waited = await _socket(client, connection=connection, wait_ms=2000)
            assert waited["frames"]
            assert waited["seq"] > 0
            await _socket(client, connection=connection, close=True)

    async def test_user_click_wakes_parked_wait_without_stalling(self):
        server = _server(CounterApp, push=True)
        async with _client(server) as client:
            connection, _ = await _open(client, start=10)
            wait_task = asyncio.create_task(_socket(client, connection=connection, wait_ms=5000))
            await asyncio.sleep(0.05)
            click_reply = await _socket(
                client, connection=connection, frames=[_event("add", 1, by=5)]
            )
            wait_reply = await asyncio.wait_for(wait_task, timeout=10.0)
            assert click_reply["closed"] is None
            assert wait_reply["closed"] is None
            combined = click_reply["frames"] + wait_reply["frames"]
            assert '"15"' in json.dumps(combined)
            await _socket(client, connection=connection, close=True)


class TestMultiProcessStateStore:
    async def test_database_state_store_rehydrates_connection_across_workers(self):
        store = DatabaseViewStateStore()
        worker_a = _server(CounterApp, state_store=store)
        worker_b = _server(CounterApp, state_store=store)

        async with _client(worker_a) as client_a:
            connection, _ = await _open(client_a, who="Ada", start=2)
            r1 = await _socket(client_a, connection=connection, frames=[_event("add", 1, by=3)])
            assert '"5"' in json.dumps(r1["frames"])

        # Worker B has never seen `connection` in its RAM; it rehydrates from DatabaseViewStateStore.
        async with _client(worker_b) as client_b:
            r2 = await _socket(client_b, connection=connection, frames=[_event("add", 2, by=4)])
            assert r2["closed"] is None
            ev_frame = next(f for f in r2["frames"] if f.get("ref") == 2)
            assert [p.get("text") for p in ev_frame["patches"]] == ["9"]
            # Closing on Worker B removes the checkpoint so a third worker gets 1006.
            await _socket(client_b, connection=connection, close=True)

        worker_c = _server(CounterApp, state_store=store)
        async with _client(worker_c) as client_c:
            r3 = await _socket(client_c, connection=connection, frames=[_event("add", 3)])
            assert r3["closed"] == 1006

    async def test_sealed_session_state_store_rehydrates_across_workers(self):
        key = generate_key()
        with override_settings(
            DJUST_STATE_STORE="djust.state_store.SealedSessionViewStateStore",
            DJUST_STATE_STORE_KEYS=[key],
        ):
            store = SealedSessionViewStateStore()
            worker_a = _server(CounterApp, state_store=store)
            worker_b = _server(CounterApp, state_store=store)
            async with _client(worker_a) as client_a:
                connection, _ = await _open(client_a, who="Ada", start=10)
                await _socket(client_a, connection=connection, frames=[_event("add", 1, by=5)])
            async with _client(worker_b) as client_b:
                r2 = await _socket(client_b, connection=connection, frames=[_event("add", 2, by=1)])
                assert '"16"' in json.dumps(r2["frames"])
                await _socket(client_b, connection=connection, close=True)

    async def test_cross_worker_owner_isolation(self):
        ada = await get_user_model().objects.acreate_user(username="mp_ada", password="x")
        eve = await get_user_model().objects.acreate_user(username="mp_eve", password="x")
        store = DatabaseViewStateStore()
        worker_a = _server(MembersApp, get_user=lambda _ctx: ada, state_store=store)
        worker_b = _server(MembersApp, get_user=lambda _ctx: eve, state_store=store)

        async with _client(worker_a) as client_a:
            connection, _ = await _open(client_a)
            await _socket(client_a, connection=connection, frames=[_event("click", 1)])
        async with _client(worker_b) as client_b:
            reply = await _socket(client_b, connection=connection, frames=[_event("click", 2)])
            assert reply["closed"] == 1006 and not reply["frames"]


class TestStaticAssetInlining:
    async def test_css_and_html_static_assets_inlined_and_unsafe_paths_skipped(self, tmp_path):
        asset_dir = tmp_path / "mcp_assets"
        asset_dir.mkdir()
        # 1x1 transparent PNG
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
        )
        (asset_dir / "logo.png").write_bytes(tiny_png)
        (asset_dir / "huge.png").write_bytes(b"\x89PNG" + b"0" * 4096)
        (asset_dir / "app.css").write_text(
            ".hero { background: url('logo.png'); }", encoding="utf-8"
        )
        (asset_dir / "extra.css").write_text(
            ".extra { background: url('/static/mcp_assets/logo.png'); }", encoding="utf-8"
        )
        (tmp_path / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

        with override_settings(STATICFILES_DIRS=[str(tmp_path)], STATIC_URL="/static/"):
            server = _server(
                AssetApp,
                stylesheets=["mcp_assets/app.css"],
                max_inline_asset_bytes=1024,
            )
            async with _client(server) as client:
                page_html = (await client.read_resource("ui://djust/show")).contents[0].text
                assert 'url("data:image/png;base64,' in page_html

                connection, mount = await _open(client)
                html = mount["html"]
                # Valid small PNG and linked stylesheet are inlined
                assert 'id="logo" src="data:image/png;base64,' in html
                assert '<style>.extra { background: url("data:image/png;base64,' in html
                assert "<link " not in html
                # Path traversal / .py and oversize assets stay un-inlined
                assert "SECRET" not in html
                assert 'id="secret" src="/static/../secret.py"' in html
                assert 'id="big" src="/static/mcp_assets/huge.png"' in html
                await _socket(client, connection=connection, close=True)


class TestNavigationAndUploads:
    async def test_dj_patch_url_change_updates_query_params_on_same_view(self):
        async with _client(_server(CounterApp)) as client:
            connection, mount = await _open(client, who="Ada")
            assert "main" in mount["html"]
            reply = await _socket(
                client,
                connection=connection,
                frames=[json.dumps({"type": "url_change", "params": {"tab": "billing"}})],
            )
            assert reply["closed"] is None
            assert "billing" in json.dumps(reply["frames"])
            await _socket(client, connection=connection, close=True)

    async def test_live_redirect_mount_only_allows_allowlisted_views(self):
        server = _server(CounterApp, allowed_views=[OtherApp])
        async with _client(server) as client:
            connection, _ = await _open(client, who="Ada")
            # Allowed target view succeeds
            ok_reply = await _socket(
                client,
                connection=connection,
                frames=[
                    json.dumps(
                        {
                            "type": "live_redirect_mount",
                            "view": "%s.OtherApp" % __name__,
                            "url": "/other/",
                            "protocol": PROTOCOL_VERSION,
                        }
                    )
                ],
            )
            assert any(
                f.get("type") == "mount" and "other view" in f.get("html", "")
                for f in ok_reply["frames"]
            )
            # Non-allowlisted view is refused
            bad_reply = await _socket(
                client,
                connection=connection,
                frames=[
                    json.dumps(
                        {
                            "type": "live_redirect_mount",
                            "view": "%s.ThirdApp" % __name__,
                            "url": "/third/",
                            "protocol": PROTOCOL_VERSION,
                        }
                    )
                ],
            )
            assert bad_reply["frames"][-1]["code"] == "mcp_app_unavailable"
            assert "third forbidden view" not in json.dumps(bad_reply["frames"])
            await _socket(client, connection=connection, close=True)

    async def test_chunked_binary_upload_over_mcp_bridge(self):
        async with _client(_server(UploadApp)) as client:
            connection, _ = await _open(client)
            upload_id = uuid.uuid4()
            ref = str(upload_id)
            content = b"hello from mcp app upload"
            reg = await _socket(
                client,
                connection=connection,
                frames=[
                    json.dumps(
                        {
                            "type": "upload_register",
                            "ref": ref,
                            "upload_name": "doc",
                            "client_name": "note.txt",
                            "client_size": len(content),
                            "client_type": "text/plain",
                        }
                    )
                ],
            )
            assert any(f.get("type") == "upload_registered" for f in reg["frames"])

            chunk_frame = b"\x01" + upload_id.bytes + struct.pack(">I", 0) + content
            complete_frame = b"\x02" + upload_id.bytes
            uploaded = await _socket(
                client,
                connection=connection,
                frames=[
                    "b64:" + base64.b64encode(chunk_frame).decode("ascii"),
                    "b64:" + base64.b64encode(complete_frame).decode("ascii"),
                ],
            )
            assert any(
                f.get("type") == "upload_progress" and f.get("status") == "complete"
                for f in uploaded["frames"]
            )

            saved = await _socket(client, connection=connection, frames=[_event("save_upload", 1)])
            assert "hello from mcp app upload" in json.dumps(saved["frames"])
            await _socket(client, connection=connection, close=True)


class TestBidirectionalContextAndConsentActions:
    async def test_declarative_context_and_push_helpers(self):
        server = _server(AgentControlledApp)
        async with _client(server) as client:
            opened = await _socket(client)
            conn = opened["connection"]
            mounted = await _socket(client, connection=conn, frames=[_mount()])
            assert mounted["modelContext"] == {"count": 1, "status_filter": "open"}

            # Unchanged context is not resent redundantly
            noop = await _socket(client, connection=conn, frames=[json.dumps({"type": "ping"})])
            assert "modelContext" not in noop

            # push_mcp_context and send_mcp_message emit bridge push events (in render effects or top-level)
            notified = await _socket(client, connection=conn, frames=[_event("notify_chat", 1)])
            events = []
            for f in notified["frames"]:
                if f.get("type") == "push_event":
                    events.append(f.get("event"))
                for eff in f.get("effects") or ():
                    if (
                        isinstance(eff, dict)
                        and (eff.get("kind") or eff.get("type")) == "push_event"
                    ):
                        events.append(eff.get("event"))
            assert "djust:mcp_context" in events
            assert "djust:mcp_message" in events
            await _socket(client, connection=conn, close=True)

    async def test_consent_gated_agent_action_allow_once_session_destructive_and_revoke(self):
        server = _server(AgentControlledApp)
        async with _client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert "show_act" in tools
            assert tools["show_act"].meta["djust"]["consent"] == "adr-005"

            conn, _ = await _open(client)

            # 1. Calling action without consent returns consent_required and prompts iframe.
            res1 = await client.call_tool(
                "show_act",
                {
                    "connection": conn,
                    "action": "set_filter",
                    "params": {"value": "overdue"},
                    "reason": "Show overdue orders",
                },
            )
            body1 = json.loads(res1.content[0].text)
            assert body1["status"] == "consent_required"
            req_id = body1["request_id"]

            # Drain the consent prompt pushed to the iframe
            prompt_reply = await _socket(client, connection=conn)
            prompt = next(
                f for f in prompt_reply["frames"] if f.get("event") == "djust:mcp_consent_request"
            )
            assert prompt["payload"]["request_id"] == req_id
            assert prompt["payload"]["action"] == "set_filter"

            # 2. User clicks "Allow once" -> action runs & updates view; next call prompts again.
            dec1 = await _socket(
                client,
                connection=conn,
                frames=[
                    json.dumps(
                        {
                            "type": "mcp_consent_decision",
                            "request_id": req_id,
                            "decision": "allow_once",
                        }
                    )
                ],
            )
            assert dec1["modelContext"]["status_filter"] == "overdue"

            # Second call still prompts because first grant was allow_once
            res2 = await client.call_tool(
                "show_act",
                {"connection": conn, "action": "set_filter", "params": {"value": "closed"}},
            )
            body2 = json.loads(res2.content[0].text)
            assert body2["status"] == "consent_required"

            # 3. User clicks "Allow session" with max_ops=2 -> executes immediately (1/2)
            await _socket(
                client,
                connection=conn,
                frames=[
                    json.dumps(
                        {
                            "type": "mcp_consent_decision",
                            "request_id": body2["request_id"],
                            "decision": "allow_session",
                            "max_ops": 2,
                        }
                    )
                ],
            )

            # Next non-destructive call executes without prompting (2/2 -> hits ops_cap)
            res3 = await client.call_tool(
                "show_act",
                {"connection": conn, "action": "set_filter", "params": {"value": "archived"}},
            )
            body3 = json.loads(res3.content[0].text)
            assert body3["status"] == "executed"
            assert body3["modelContext"]["status_filter"] == "archived"
            assert body3["ops_remaining"] == 0

            # 4. Grant a fresh click session envelope and verify destructive action STILL prompts!
            res4 = await client.call_tool(
                "show_act",
                {"connection": conn, "action": "set_filter", "params": {"value": "active"}},
            )
            req4 = json.loads(res4.content[0].text)["request_id"]
            await _socket(
                client,
                connection=conn,
                frames=[
                    json.dumps(
                        {
                            "type": "mcp_consent_decision",
                            "request_id": req4,
                            "decision": "allow_session",
                            "max_ops": 10,
                        }
                    )
                ],
            )
            dest = await client.call_tool("show_act", {"connection": conn, "action": "wipe_all"})
            dest_body = json.loads(dest.content[0].text)
            assert dest_body["status"] == "consent_required"
            assert dest_body["destructive"] is True

            # 5. Instant revocation from the iframe blocks subsequent calls immediately.
            await _socket(
                client,
                connection=conn,
                frames=[json.dumps({"type": "mcp_consent_decision", "decision": "revoke"})],
            )
            after_revoke = await client.call_tool(
                "show_act",
                {"connection": conn, "action": "set_filter", "params": {"value": "new"}},
            )
            assert json.loads(after_revoke.content[0].text)["status"] == "consent_required"

            # 6. Undeclared handler is refused and audit log captures the full lifecycle.
            undeclared = await client.call_tool(
                "show_act", {"connection": conn, "action": "internal_only"}
            )
            assert _is_error(undeclared)
            audit = get_audit_log(server, "show")
            outcomes = {entry["outcome"] for entry in audit}
            assert {
                "consent_requested",
                "granted_once",
                "granted_session",
                "executed",
                "revoked",
                "refused",
            } <= outcomes
            await _socket(client, connection=conn, close=True)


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
