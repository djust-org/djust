"""GA-11 (#4525): Streaming initial lazy @islands & cross-page LiveTaskMixin tray with retention.

Covers:
1. Opt-in out-of-order HTTP streaming flush (``StreamingHttpResponse``) for
   ``@island(..., lazy=True, stream=True)`` on ASGI (parallel out-of-order via
   ``ChunkEmitter`` / ``arender_chunks``) and WSGI (progressive flush after shell),
   including CSP nonce propagation, error placeholders, and timeouts.
2. Configurable ``LiveTaskRun`` retention/pruning (``DJUST_CONFIG`` settings,
   ``clear_live_tasks``, ``prune_scope_tasks``, automatic throttled pruning).
3. Typed ``TaskArtifact`` and ``TaskResult`` metadata (safe URL validation,
   ``run.add_artifact()`` / ``aadd_artifact()``, template rendering in
   ``djust/live_task.html``).
4. Sticky global task tray (``StickyLiveView`` + ``LiveTaskMixin`` /
   ``LiveTaskTrayView``) surviving ``live_redirect`` navigation with real
   WebSocket push updates, user isolation, and cancel/dismiss actions.
"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import re
import threading
import time
import uuid

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.sessions.backends.db import SessionStore
from django.core.handlers.asgi import ASGIRequest
from django.http import HttpResponse, StreamingHttpResponse
from django.template import engines
from django.test import RequestFactory, override_settings
from django.urls import path
from django.utils import timezone

import djust
from djust import (
    LiveTaskMixin,
    LiveTaskTrayView,
    LiveView,
    StickyLiveView,
    TaskArtifact,
    TaskResult,
    event_handler,
    live_task,
)
from djust import live_tasks as live_tasks_mod
from djust.islands import has_streaming_islands, island
from djust.live_tasks import clear_live_tasks, prune_scope_tasks
from djust.models import LiveTaskRun
from djust.testing import LiveViewTestClient
from djust.tests._frames import legacy_type
from djust.websocket import LiveViewConsumer

MODULE = __name__

try:
    from django.tasks import task as _task  # noqa: F401
except ImportError:
    BACKENDS = "django_tasks.backends"
else:
    BACKENDS = "django.tasks.backends"

IMMEDIATE = {"default": {"BACKEND": f"{BACKENDS}.immediate.ImmediateBackend"}}
DUMMY = {"default": {"BACKEND": f"{BACKENDS}.dummy.DummyBackend"}}

pytestmark = [pytest.mark.django_db(transaction=True)]


# ---------------------------------------------------------------------------
# Fixtures & templates for streaming islands
# ---------------------------------------------------------------------------

STREAM_TEMPLATES = {
    "stream_page.html": (
        "<!DOCTYPE html><html><head><title>Stream</title></head><body>"
        "<div dj-root><h1>Dashboard</h1>{{ slow_box }}{{ fast_box }}</div>"
        "</body></html>"
    ),
    "stream_fail_page.html": (
        "<!DOCTYPE html><html><head><title>Fail</title></head><body>"
        "<div dj-root><h1>Dashboard</h1>{{ broken_box }}{{ timeout_box }}</div>"
        "</body></html>"
    ),
    "stream_box.html": '<section class="box-loaded">{{ label }}:{{ value }}</section>',
    "stream_wait.html": (
        '<p class="wait">{% if failed %}Island failed — retry{% else %}Loading...{% endif %}</p>'
    ),
}

ORDER: list[str] = []
FAIL_ISLAND = {"flag": False}


class StreamingDashboardView(LiveView):
    exposure_policy = "explicit"
    login_required = False
    template_name = "stream_page.html"

    @island("stream_box.html", lazy=True, stream=True, placeholder="stream_wait.html")
    def slow_box(self):
        time.sleep(0.06)
        ORDER.append("slow")
        return {"label": "slow", "value": 1}

    @island("stream_box.html", lazy=True, stream=True, placeholder="stream_wait.html")
    def fast_box(self):
        ORDER.append("fast")
        return {"label": "fast", "value": 2}


class StreamingFailView(LiveView):
    exposure_policy = "explicit"
    login_required = False
    template_name = "stream_fail_page.html"

    @island("stream_box.html", lazy=True, stream=True, placeholder="stream_wait.html")
    def broken_box(self):
        if FAIL_ISLAND["flag"]:
            raise RuntimeError("SECRET_DB_PASSWORD_LEAK")
        return {"label": "ok", "value": 1}

    @island("stream_box.html", lazy=True, stream=True)
    def timeout_box(self):
        return {"label": "late", "value": 9}


class PlainLazyIslandView(LiveView):
    exposure_policy = "explicit"
    login_required = False
    template = "<div dj-root>{{ plain_box }}</div>"

    @island("stream_box.html", lazy=True, placeholder="stream_wait.html")
    def plain_box(self):
        return {"label": "plain", "value": 3}


@pytest.fixture
def stream_templates(settings):
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "APP_DIRS": False,
            "OPTIONS": {
                "loaders": [("django.template.loaders.locmem.Loader", STREAM_TEMPLATES)],
            },
        }
    ]
    engines._engines = {}
    ORDER.clear()
    FAIL_ISLAND["flag"] = False
    yield
    engines._engines = {}


def _asgi_get_request(path_str: str = "/stream/", *, csp_nonce: str | None = None) -> ASGIRequest:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path_str,
        "raw_path": path_str.encode("utf-8"),
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }
    request = ASGIRequest(scope, io.BytesIO(b""))  # type: ignore[arg-type]
    request.user = AnonymousUser()
    request.session = SessionStore()
    request.session.create()
    if csp_nonce is not None:
        request.csp_nonce = csp_nonce
    return request


# ---------------------------------------------------------------------------
# 1. Streaming initial @islands tests
# ---------------------------------------------------------------------------


def test_island_stream_validation_and_detection():
    with pytest.raises(TypeError, match="needs lazy=True"):

        class _BadStream(LiveView):
            @island("stream_box.html", stream=True)
            def box(self):
                return {}

    with pytest.raises(ValueError, match="above zero"):

        class _BadTimeout(LiveView):
            @island("stream_box.html", lazy=True, stream=True, stream_timeout=0)
            def box(self):
                return {}

    assert has_streaming_islands(StreamingDashboardView) is True
    assert has_streaming_islands(PlainLazyIslandView) is False


@pytest.mark.asyncio
async def test_asgi_streaming_islands_flush_first_paint_then_fills(stream_templates):
    """ASGI GET flushes shell+placeholders first paint, then fill envelopes after </html>."""
    request = await sync_to_async(_asgi_get_request)("/stream/", csp_nonce="nonce-abc123")
    view_fn = StreamingDashboardView.as_view()
    response = await view_fn(request)

    assert isinstance(response, StreamingHttpResponse)
    assert response["X-Djust-Streaming"] == "1"
    assert response["X-Djust-Streaming-Phase"] == "2"
    assert not response.has_header("Content-Length")

    chunks: list[bytes] = []
    async for raw in response.streaming_content:
        chunks.append(raw if isinstance(raw, bytes) else raw.encode("utf-8"))

    # Shell + body chunks arrive before island fill chunks
    body_close_idx = next(i for i, c in enumerate(chunks) if b"</html>" in c)
    initial_paint = b"".join(chunks[: body_close_idx + 1]).decode("utf-8")
    trailing_fills = [c.decode("utf-8") for c in chunks[body_close_idx + 1 :]]

    # First paint contains placeholders and NO loaded island values yet
    assert 'data-id="island-slow_box"' in initial_paint
    assert 'data-id="island-fast_box"' in initial_paint
    assert "Loading..." in initial_paint
    assert "slow:1" not in initial_paint
    assert "fast:2" not in initial_paint

    # Both island fill envelopes landed AFTER </html> with CSP nonce & lazyFill activator
    assert len(trailing_fills) == 2
    joined_fills = "".join(trailing_fills)
    assert 'id="djl-fill-island-slow_box"' in joined_fills
    assert 'id="djl-fill-island-fast_box"' in joined_fills
    assert "slow:1" in joined_fills
    assert "fast:2" in joined_fills
    assert 'window.djust,"island-slow_box")</script>' in joined_fills
    assert 'window.djust,"island-fast_box")</script>' in joined_fills
    assert 'nonce="nonce-abc123"' in joined_fills


class TogetherView(LiveView):
    """``slow_box`` returns only once ``fast_box`` has: they must run at the same time."""

    exposure_policy = "explicit"
    login_required = False
    template_name = "stream_page.html"
    fast_done = threading.Event()

    @island("stream_box.html", lazy=True, stream=True)
    def slow_box(self):
        assert self.fast_done.wait(4)
        time.sleep(0.05)
        return {"label": "slow", "value": 1}

    @island("stream_box.html", lazy=True, stream=True)
    def fast_box(self):
        self.fast_done.set()
        return {"label": "fast", "value": 2}


class StuckView(LiveView):
    """``slow_box`` takes longer than the page waits; ``fast_box`` does not."""

    exposure_policy = "explicit"
    login_required = False
    template_name = "stream_page.html"
    release = threading.Event()

    @island(
        "stream_box.html",
        lazy=True,
        stream=True,
        stream_timeout=0.3,
        placeholder="stream_wait.html",
    )
    def slow_box(self):
        self.release.wait(10)
        return {"label": "slow", "value": 1}

    @island("stream_box.html", lazy=True, stream=True, stream_timeout=0.3)
    def fast_box(self):
        return {"label": "fast", "value": 2}


def _wsgi_request():
    request = RequestFactory().get("/stream/")
    request.user = AnonymousUser()
    request.session = SessionStore()
    request.session.create()
    return request


async def _fills(view_class, transport):
    """The envelopes that follow the page."""
    if transport == "asgi":
        request = await sync_to_async(_asgi_get_request)("/stream/")
        response = await view_class.as_view()(request)
        chunks = [bytes(c).decode() async for c in response.streaming_content]
    else:

        def run():
            response = view_class().get(_wsgi_request())
            return [bytes(c).decode() for c in response.streaming_content]

        chunks = await asyncio.to_thread(run)
    return [c for c in chunks if "<template id=" in c]


@pytest.mark.parametrize("transport", ["asgi", "wsgi"])
@pytest.mark.asyncio
async def test_islands_load_together_and_arrive_as_they_finish(stream_templates, transport):
    TogetherView.fast_done.clear()
    fills = await _fills(TogetherView, transport)
    assert ["fast:2" in fills[0], "slow:1" in fills[1]] == [True, True]


@pytest.mark.parametrize("transport", ["asgi", "wsgi"])
@pytest.mark.asyncio
async def test_stream_timeout_bounds_the_response(stream_templates, transport):
    """The page ends without the stuck island, whose placeholder still says it loads."""
    StuckView.release.clear()
    try:
        fills = await _fills(StuckView, transport)
    finally:
        StuckView.release.set()
    # Had the page waited for it, the island would be here with its data.
    assert "fast:2" in fills[0]
    assert "Loading..." in fills[1] and "failed" not in fills[1]


@pytest.mark.parametrize("transport", ["asgi", "wsgi"])
@pytest.mark.asyncio
async def test_streaming_island_that_raises_shows_failed(stream_templates, transport):
    FAIL_ISLAND["flag"] = True
    fills = await _fills(StreamingFailView, transport)
    broken = next(f for f in fills if "broken_box" in f)
    assert "Island failed" in broken
    assert "SECRET_DB_PASSWORD_LEAK" not in "".join(fills)


def test_a_load_inside_a_transaction_stays_on_its_thread(stream_templates):
    """A ``TestCase``'s rows exist in its own transaction: another thread sees none."""
    from django.db import transaction

    seen = []

    class RowsView(StreamingDashboardView):
        @island("stream_box.html", lazy=True, stream=True)
        def fast_box(self):
            seen.append((threading.get_ident(), User.objects.filter(username="inside").count()))
            return {"label": "fast", "value": 2}

    with transaction.atomic():
        User.objects.create(username="inside")
        list(RowsView().get(_wsgi_request()).streaming_content)
        transaction.set_rollback(True)
    assert seen == [(threading.get_ident(), 1)]


# -- the connection takes over ----------------------------------------------


async def _stream_then_mount(view_class, *, token=None, session=None):
    """Read the page to its end, then mount it over a socket as the browser does."""
    request = await sync_to_async(_asgi_get_request)("/stream/")
    response = await view_class.as_view()(request)
    page = "".join([bytes(c).decode() async for c in response.streaming_content])
    if token is None:
        token = re.search(r'name="djust-islands" content="([^"]+)"', page).group(1)
    socket = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/live/")
    socket.scope["session"] = session or request.session
    socket.scope["user"] = AnonymousUser()
    assert (await socket.connect())[0]
    await socket.receive_json_from()
    await socket.send_json_to(
        {
            "type": "mount",
            "view": f"{MODULE}.{view_class.__name__}",
            "url": "/stream/",
            "params": {},
            "has_prerendered": True,
            "islands": token,
        }
    )
    frame = await socket.receive_json_from()
    assert frame["type"] == "mount", frame
    return socket, frame["html"], token


@pytest.mark.asyncio
async def test_mount_keeps_the_streamed_islands_without_loading_them_again(stream_templates):
    socket, html, token = await _stream_then_mount(StreamingDashboardView)
    assert "slow:1" in html and "fast:2" in html and "Loading..." not in html
    assert sorted(ORDER) == ["fast", "slow"]
    await socket.disconnect()

    # Kept once: a second mount with the token loads as a lazy island does.
    socket, html, _token = await _stream_then_mount(StreamingDashboardView, token=token)
    assert "Loading..." in html
    await socket.disconnect()


@pytest.mark.asyncio
async def test_another_session_does_not_get_the_kept_islands(stream_templates):
    def other():
        session = SessionStore()
        session.create()
        return session

    socket, html, _token = await _stream_then_mount(
        StreamingDashboardView, session=await sync_to_async(other)()
    )
    assert "slow:1" not in html and "Loading..." in html
    await socket.disconnect()


@pytest.mark.parametrize("token", ["", "x", 7, ["a"], {"a": 1}, "../" * 12, "a" * 5000])
@pytest.mark.asyncio
async def test_a_made_up_token_is_ignored(stream_templates, token):
    socket, html, _token = await _stream_then_mount(StreamingDashboardView, token=token)
    assert "Loading..." in html
    await socket.disconnect()


@pytest.mark.asyncio
async def test_mount_keeps_a_failure_as_a_failure(stream_templates):
    FAIL_ISLAND["flag"] = True
    socket, html, _token = await _stream_then_mount(StreamingFailView)
    assert "Island failed" in html
    await socket.disconnect()


def test_a_kept_island_knows_the_tables_it_read(stream_templates):
    """A later write to one of them reloads it, as if this view had loaded it."""
    from djust._internal.state import held_rows as _held_rows
    from djust._internal.render import island_stream as _island_stream

    class RowsView(StreamingDashboardView):
        @island("stream_box.html", lazy=True, stream=True)
        def fast_box(self):
            return {"label": "users", "value": User.objects.count()}

    page = RowsView()
    list(page.get(_wsgi_request()).streaming_content)
    mounted = RowsView()
    mounted.request = page.request
    mounted.__dict__["_island_fills"] = page.__dict__["_island_fills"]
    _island_stream.adopt(mounted.fast_box)
    assert mounted.fast_box.loaded and not mounted.fast_box.needs_load()
    _held_rows.mark_tree(mounted, frozenset({"django_session"}))
    assert not mounted.fast_box.needs_load()
    _held_rows.mark_tree(mounted, frozenset({"auth_user"}))
    assert mounted.fast_box.needs_load()


def test_wsgi_streaming_islands_flush_progressively_and_plain_lazy_unchanged(stream_templates):
    rf = RequestFactory()
    req = rf.get("/stream/")
    req.user = AnonymousUser()
    req.session = SessionStore()
    req.session.create()

    response = StreamingDashboardView().get(req)
    assert isinstance(response, StreamingHttpResponse)
    assert response["X-Djust-Streaming"] == "1"

    chunks = [c.decode("utf-8") if isinstance(c, bytes) else c for c in response.streaming_content]
    body_close_idx = next(i for i, c in enumerate(chunks) if "</html>" in c)
    shell = "".join(chunks[: body_close_idx + 1])
    fills = "".join(chunks[body_close_idx + 1 :])

    assert 'data-id="island-slow_box"' in shell
    assert "slow:1" not in shell
    assert 'id="djl-fill-island-slow_box"' in fills
    assert "slow:1" in fills
    assert "fast:2" in fills

    # Plain lazy=True (stream=False) still returns standard HttpResponse
    plain_resp = PlainLazyIslandView().get(req)
    assert isinstance(plain_resp, HttpResponse)
    assert not isinstance(plain_resp, StreamingHttpResponse)
    assert b"djust-loading" in plain_resp.content


# ---------------------------------------------------------------------------
# 2. LiveTask typed artifacts, retention & auto-pruning tests
# ---------------------------------------------------------------------------


@live_task
def export_with_artifacts(run, count: int):
    for i in range(1, count + 1):
        run.progress(i, count, f"Row {i}")
    return TaskResult(
        summary=f"Exported {count} orders",
        data={"rows": count},
        artifacts=(
            TaskArtifact(
                url=f"/exports/orders-{count}.csv",
                label="Download CSV",
                filename=f"orders-{count}.csv",
                content_type="text/csv",
                size_bytes=2048,
            ),
        ),
    )


@live_task
def export_via_add_artifact(run, count: int):
    run.add_artifact(
        f"/exports/report-{count}.pdf",
        label="PDF Report",
        filename=f"report-{count}.pdf",
        size_bytes=1_572_864,
    )
    return {"rows": count}


@live_task
async def async_export_artifact(run, count: int):
    await run.aprogress(count, count, "Done")
    await run.aadd_artifact("/exports/async.json", label="JSON", size_bytes=512)
    return {"ok": True}


def test_task_artifact_url_validation_and_human_size():
    art = TaskArtifact(url="/exports/a.csv", label="CSV", filename="a.csv", size_bytes=2048)
    assert art.human_size == "2.0 KB"
    assert TaskArtifact(url="https://example.com/a.csv", size_bytes=500).human_size == "500 B"
    assert TaskArtifact(url="/a.csv", size_bytes=None).human_size == ""

    for bad_url in ("javascript:alert(1)", "data:text/html,<script>", "//evil.com/x", "", "   "):
        with pytest.raises(ValueError):
            TaskArtifact(url=bad_url)

    with pytest.raises(ValueError):
        TaskArtifact(url="/ok.csv", size_bytes=-1)
    with pytest.raises(ValueError):
        TaskArtifact(url="/ok.csv", size_bytes=True)  # type: ignore[arg-type]


@override_settings(TASKS=IMMEDIATE)
def test_typed_task_result_and_artifacts_render_in_template():
    class ArtifactView(LiveTaskMixin, LiveView):
        exposure_policy = "explicit"
        login_required = False
        template = (
            "<div dj-root>"
            "{% for key, task in live_tasks.items %}"
            '{% include "djust/live_task.html" with task=task %}'
            "{% endfor %}</div>"
        )

        @event_handler
        def run_typed(self):
            self.start_task(export_with_artifacts, 5)

        @event_handler
        def run_added(self):
            self.start_task(export_via_add_artifact, 3)

        @event_handler
        def run_async_added(self):
            self.start_task(async_export_artifact, 2)

    user = User.objects.create_user(username=f"art_{uuid.uuid4().hex[:6]}", password="x")
    client = LiveViewTestClient(ArtifactView, user=user)
    client.mount()

    client.send_event("run_typed")
    task = client.view_instance.live_tasks["export_with_artifacts"]
    assert task.status == "succeeded"
    assert task.summary == "Exported 5 orders"
    assert task.result == {"rows": 5}
    assert len(task.artifacts) == 1
    assert task.artifacts[0].url == "/exports/orders-5.csv"
    assert task.artifacts[0].human_size == "2.0 KB"

    html = client.render()
    assert "Exported 5 orders" in html
    assert 'href="/exports/orders-5.csv"' in html
    assert 'download="orders-5.csv"' in html
    assert "Download CSV (2.0 KB)" in html

    client.send_event("run_added")
    added = client.view_instance.live_tasks["export_via_add_artifact"]
    assert added.result == {"rows": 3}
    assert added.artifacts[0].label == "PDF Report"
    assert added.artifacts[0].human_size == "1.5 MB"

    client.send_event("run_async_added")
    async_added = client.view_instance.live_tasks["async_export_artifact"]
    assert async_added.status == "succeeded"
    assert async_added.result == {"ok": True}
    assert len(async_added.artifacts) == 1
    assert async_added.artifacts[0].url == "/exports/async.json"
    assert async_added.artifacts[0].human_size == "512 B"

    # Tampered DB row with unsafe URL is safely filtered on read
    LiveTaskRun.objects.filter(key="export_via_add_artifact").update(
        result={
            "__djust_task_result__": 1,
            "summary": "Tampered",
            "data": {},
            "artifacts": [{"url": "javascript:alert(1)", "label": "XSS"}],
        }
    )
    client.view_instance._load_live_tasks()
    tampered = client.view_instance.live_tasks["export_via_add_artifact"]
    assert tampered.artifacts == ()


def test_retention_config_and_auto_pruning():
    now = timezone.now()
    scope_a = "a" * 64
    scope_b = "b" * 64

    def _mk(key: str, status: str, days_ago: float, scope: str = scope_a) -> None:
        ts = now - datetime.timedelta(days=days_ago)
        LiveTaskRun.objects.create(
            slot=uuid.uuid4().hex + uuid.uuid4().hex,
            scope=scope,
            key=key,
            run_id=uuid.uuid4().hex,
            status=status,
            created_at=ts,
            updated_at=ts,
        )

    _mk("old_done", "succeeded", 5)
    _mk("fresh_done", "succeeded", 1)
    _mk("dead_running", "running", 12)
    _mk("live_running", "running", 1)

    # Configured retention: 3 days finished, 10 days stale active
    with override_settings(
        DJUST_CONFIG={"live_task_retention_days": 3, "live_task_stale_active_days": 10}
    ):
        removed = clear_live_tasks()
    assert removed == 2
    remaining = set(LiveTaskRun.objects.values_list("key", flat=True))
    assert remaining == {"fresh_done", "live_running"}

    # Per-scope cap keeps newest N finished rows and leaves active & other scopes intact
    _mk("f1", "succeeded", 0.5, scope=scope_a)
    _mk("f2", "failed", 0.2, scope=scope_a)
    _mk("f3", "cancelled", 0.1, scope=scope_a)
    _mk("other_done", "succeeded", 0.8, scope=scope_b)
    pruned = prune_scope_tasks(scope_a, max_finished=2)
    assert pruned == 2
    scope_a_keys = set(LiveTaskRun.objects.filter(scope=scope_a).values_list("key", flat=True))
    assert scope_a_keys == {"f2", "f3", "live_running"}
    assert LiveTaskRun.objects.filter(scope=scope_b, key="other_done").exists()

    # Automatic opportunistic pruning during task start honors interval & auto_prune flag
    _mk("auto_expired", "succeeded", 10, scope=scope_b)
    live_tasks_mod._last_auto_prune_at = 0.0
    with override_settings(
        DJUST_CONFIG={
            "live_task_auto_prune": False,
            "live_task_retention_days": 3,
            "live_task_prune_interval": 0,
        }
    ):
        assert live_tasks_mod._maybe_auto_prune(scope=scope_b) == 0
        assert LiveTaskRun.objects.filter(key="auto_expired").exists()

    with override_settings(
        DJUST_CONFIG={
            "live_task_auto_prune": True,
            "live_task_retention_days": 3,
            "live_task_prune_interval": 0,
        }
    ):
        assert live_tasks_mod._maybe_auto_prune(scope=scope_b) >= 1
        assert not LiveTaskRun.objects.filter(key="auto_expired").exists()


# ---------------------------------------------------------------------------
# 3. Sticky global task tray (StickyLiveView + LiveTaskMixin) across live_redirect
# ---------------------------------------------------------------------------


class GlobalTaskTray(LiveTaskTrayView):
    """Concrete sticky global task tray tracking mount count for navigation tests."""

    sticky_id = "global-task-tray"
    mounts = 0

    def mount(self, request, **kwargs):
        type(self).mounts += 1


def _page_shell(view_name: str, body: str) -> str:
    return (
        f'{{% load live_tags %}}<div dj-root dj-view="{MODULE}.{view_name}" dj-id="0">'
        f"{body}"
        f'{{% live_render "{MODULE}.GlobalTaskTray" sticky=True %}}'
        "</div>"
    )


class OrdersPage(LiveTaskMixin, LiveView):
    exposure_policy = "explicit"
    login_required = False
    live_task_scope = "global"
    template = _page_shell(
        "OrdersPage",
        '<h1>Orders</h1><button dj-click="start_export">Export</button>',
    )

    @event_handler
    def start_export(self):
        self.start_task(export_with_artifacts, 4)


class ReportsPage(LiveView):
    """Destination page that does NOT mix in LiveTaskMixin — only hosts the sticky tray."""

    exposure_policy = "explicit"
    login_required = False
    template = _page_shell("ReportsPage", "<h1>Reports</h1>")


urlpatterns = [
    path("orders/", OrdersPage.as_view()),
    path("reports/", ReportsPage.as_view()),
]

WS_SETTINGS = dict(
    LIVEVIEW_ALLOWED_MODULES=[MODULE, "djust.live_tasks"],
    DJUST_LIVE_RENDER_ALLOWED_MODULES=[MODULE, "djust.live_tasks"],
    ROOT_URLCONF=MODULE,
    DEBUG=False,
    TASKS=DUMMY,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)


@pytest.mark.asyncio
async def test_sticky_global_task_tray_survives_live_redirect_and_receives_live_updates():
    """Task started on /orders/ stays visible in sticky tray across live_redirect to /reports/,
    receives live channel-layer completion push with downloadable artifact, and can be dismissed."""
    GlobalTaskTray.mounts = 0
    user = await sync_to_async(User.objects.create_user)(
        username=f"tray_{uuid.uuid4().hex[:6]}", password="x"
    )
    other_user = await sync_to_async(User.objects.create_user)(
        username=f"other_{uuid.uuid4().hex[:6]}", password="x"
    )
    from django.test import Client as DjangoClient

    def _logged_in_session(u):
        c = DjangoClient()
        c.force_login(u)
        return SessionStore(c.session.session_key)

    session = await sync_to_async(_logged_in_session)(user)

    async def _receive_until(comm, pred, limit=15):
        seen = []
        for _ in range(limit):
            raw = await comm.receive_output()
            if raw["type"] != "websocket.send":
                raise AssertionError(f"Socket sent {raw!r} after seeing: {seen!r}")
            msg = json.loads(raw["text"])
            seen.append(msg)
            if pred(msg):
                return msg, seen
        raise AssertionError(f"Never received matching frame; saw: {seen}")

    with override_settings(**WS_SETTINGS):
        comm = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/live/")
        comm.scope["user"] = user
        comm.scope["session"] = session
        connected, _ = await comm.connect()
        assert connected
        try:
            await comm.receive_json_from()  # connect frame

            # 1. Mount /orders/ with sticky GlobalTaskTray
            await comm.send_json_to(
                {
                    "type": "mount",
                    "view": f"{MODULE}.OrdersPage",
                    "url": "/orders/",
                    "protocol": 2,
                }
            )
            mount_a, _ = await _receive_until(comm, lambda m: legacy_type(m) == "mount")
            assert "global-task-tray" in mount_a["html"]
            assert GlobalTaskTray.mounts == 1

            # 2. Start background task on /orders/ (DummyBackend leaves it queued)
            await comm.send_json_to(
                {"type": "event", "event": "start_export", "params": {}, "ref": 1}
            )
            await _receive_until(comm, lambda m: m.get("ref") == 1)

            row = await sync_to_async(LiveTaskRun.objects.get)(key="export_with_artifacts")
            assert row.status == "queued"

            # Verify another user's GlobalTaskTray is strictly isolated
            other_client = await sync_to_async(
                lambda: LiveViewTestClient(GlobalTaskTray, user=other_user)
            )()
            await sync_to_async(other_client.mount)()
            assert await sync_to_async(lambda: other_client.view_instance.live_tasks)() == {}

            # 3. Navigate via live_redirect to /reports/ (no LiveTaskMixin on ReportsPage!)
            mounts_before_redirect = GlobalTaskTray.mounts
            await comm.send_json_to(
                {
                    "type": "live_redirect_mount",
                    "view": f"{MODULE}.ReportsPage",
                    "url": "/reports/",
                    "protocol": 2,
                }
            )
            mount_b, _ = await _receive_until(
                comm, lambda m: legacy_type(m) == "mount" and "Reports" in m.get("html", "")
            )
            # Sticky tray survived without remounting!
            assert GlobalTaskTray.mounts == mounts_before_redirect
            assert 'dj-sticky-slot="global-task-tray"' in mount_b["html"]

            # 4. Simulate worker finishing the task with a typed TaskResult + TaskArtifact
            await sync_to_async(export_with_artifacts.func)(4, _djust_run=row.run_id)

            # Sticky tray receives live broadcast frame on /reports/ with artifact download link!
            tray_frame, _ = await _receive_until(
                comm,
                lambda m: (
                    m.get("view_id") == "global-task-tray"
                    and "Exported 4 orders" in m.get("html", "")
                ),
            )
            assert 'href="/exports/orders-4.csv"' in tray_frame["html"]
            assert "Download CSV (2.0 KB)" in tray_frame["html"]
            assert "Clear finished" in tray_frame["html"]

            # 5. Dismiss finished tasks directly from the sticky tray on /reports/
            await comm.send_json_to(
                {
                    "type": "event",
                    "event": "dismiss_finished_tasks",
                    "params": {"view_id": "global-task-tray"},
                    "ref": 2,
                }
            )
            dismiss_frame, _ = await _receive_until(
                comm, lambda m: m.get("view_id") == "global-task-tray"
            )
            assert "Exported 4 orders" not in dismiss_frame["html"]
            assert not await sync_to_async(
                LiveTaskRun.objects.filter(key="export_with_artifacts").exists
            )()
        finally:
            await comm.disconnect()


def test_public_exports_include_ga11_symbols():
    assert djust.StickyLiveView is StickyLiveView
    assert djust.TaskArtifact is TaskArtifact
    assert djust.TaskResult is TaskResult
    assert djust.LiveTaskTrayView is LiveTaskTrayView
    assert StickyLiveView.sticky is True
