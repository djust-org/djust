"""End-to-end tests for GA-7 (#4521): live turn-timing flamebar streaming.

Verifies per-turn phase timing streaming (``handler``, ``db_queries``,
``db_ms``, ``render``, ``diff``, ``send``, ``patch_bytes``, ``retained_kb``)
and slow-turn highlights (N+1 query spike, large state serialization,
full-HTML fallback reason) across WebSocket, SSE, and HTTP fallback, plus
strict zero-overhead behavior when ``DEBUG=False`` and ``tracing=False``.
"""

from __future__ import annotations

import json
import sys

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Group
from django.test import Client, override_settings
from django.urls import include, path

from djust import LiveView, event_handler, state, turns
from djust.observability import timings, tracing
from djust.sse import sse_urlpatterns
from djust.testing import open_live_page

pytestmark = pytest.mark.django_db(transaction=True)

MOD = __name__

REQUIRED_TIMING_KEYS = {
    "turn_id",
    "event",
    "transport",
    "handler",
    "db_queries",
    "db_ms",
    "render",
    "diff",
    "send",
    "total",
    "patch_bytes",
    "html_bytes",
    "patch_count",
    "retained_kb",
    "state_bytes",
    "fallback_reason",
    "n_plus_one",
    "highlights",
}


class FlamebarView(LiveView):
    template = (
        '<div dj-root dj-id="0">'
        "<span>count={{ count }}</span>"
        "<span>groups={{ group_count }}</span>"
        "<span>blob={{ blob_len }}</span>"
        "</div>"
    )
    count = state(0)
    blob = state("", client=True)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["group_count"] = Group.objects.count()
        ctx["blob_len"] = len(self.blob)
        return ctx

    @event_handler()
    def bump(self):
        # One query inside handler + one inside get_context_data -> >= 2 queries.
        list(Group.objects.filter(name="g0"))
        self.count += 1

    @event_handler()
    def trigger_n_plus_one(self):
        for i in range(5):
            list(Group.objects.filter(name=f"item-{i}"))
        self.count += 1

    @event_handler()
    def trigger_large_state(self):
        # > 32 KB serialized state triggers large_state highlight.
        self.blob = "x" * 40_000
        self.count += 1

    @event_handler()
    def trigger_force_html(self):
        self._force_full_html = True
        self.count += 1

    @event_handler()
    def check_recording(self):
        self._was_recording = tracing.recording()
        self.count += 1


setattr(sys.modules[MOD], "FlamebarView", FlamebarView)
urlpatterns = [
    path("flamebar/", FlamebarView.as_view()),
    path("djust/", include(sse_urlpatterns)),
]


@pytest.fixture(autouse=True)
def _base_settings():
    turns.reset_chain()
    timings._clear_timings()
    with override_settings(
        ROOT_URLCONF=MOD,
        LIVEVIEW_ALLOWED_MODULES=[MOD],
        ALLOWED_HOSTS=["*"],
    ):
        yield
    turns.reset_chain()
    timings._clear_timings()


def _assert_valid_turn_timing(tt: dict, *, transport: str, event: str) -> None:
    assert REQUIRED_TIMING_KEYS <= set(tt), set(tt)
    assert tt["transport"] == transport
    assert tt["event"] == event
    assert isinstance(tt["turn_id"], int) and tt["turn_id"] > 0
    for key in ("handler", "db_ms", "render", "diff", "send", "total", "retained_kb"):
        assert isinstance(tt[key], (int, float)) and tt[key] >= 0.0, (key, tt[key])
    assert isinstance(tt["db_queries"], int) and tt["db_queries"] >= 0
    assert isinstance(tt["patch_bytes"], int) and tt["patch_bytes"] >= 0
    assert isinstance(tt["html_bytes"], int) and tt["html_bytes"] >= 0
    assert isinstance(tt["highlights"], list)


# ---------------------------------------------------------------------------
# 1. Streaming across WebSocket, SSE, and HTTP fallback under DEBUG=True
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_streams_turn_timing_under_debug_without_tracing():
    with override_settings(DEBUG=True, DJUST_CONFIG={}):
        assert not tracing.enabled()
        assert tracing.debug_panel_tracing()

        page = await sync_to_async(open_live_page)("/flamebar/")
        live = await page.connect(timeout=30)
        try:
            frame = await live.send_event("bump")
        finally:
            await live.disconnect()

    assert "_debug" in frame
    tt = frame["_debug"]["turn_timing"]
    _assert_valid_turn_timing(tt, transport="ws", event="bump")
    assert tt["db_queries"] >= 2
    assert tt["db_ms"] > 0.0
    assert tt["patch_bytes"] > 0
    assert tt["retained_kb"] > 0.0
    assert tt["fallback_reason"] is None
    # Debug-only capture must NOT record traced phase stats when tracing=False.
    assert all("traced_turns" not in row for row in timings.get_turn_timing_stats())


@pytest.mark.asyncio
async def test_sse_streams_turn_timing_under_debug_without_tracing():
    with override_settings(DEBUG=True, DJUST_CONFIG={}):
        assert not tracing.enabled()
        page = await sync_to_async(open_live_page)("/flamebar/")
        live = await page.connect_sse(timeout=30)
        try:
            frame = await live.send_event("bump")
        finally:
            await live.close()

    assert "_debug" in frame
    tt = frame["_debug"]["turn_timing"]
    _assert_valid_turn_timing(tt, transport="sse", event="bump")
    assert tt["db_queries"] >= 2
    assert tt["db_ms"] > 0.0
    assert tt["patch_bytes"] > 0
    assert tt["retained_kb"] > 0.0
    assert tt["fallback_reason"] is None


def test_http_fallback_streams_turn_timing_under_debug_without_tracing():
    with override_settings(DEBUG=True, DJUST_CONFIG={}):
        client = Client()
        get_resp = client.get("/flamebar/")
        assert get_resp.status_code == 200
        # tracing=False: GET must not emit Server-Timing.
        assert "Server-Timing" not in get_resp

        post_resp = client.post(
            "/flamebar/",
            data=json.dumps({"event": "bump", "params": {}}),
            content_type="application/json",
            headers={"X-Djust-Event": "bump"},
        )
        assert post_resp.status_code == 200
        assert "Server-Timing" not in post_resp
        body = post_resp.json()

    assert "_debug" in body
    tt = body["_debug"]["turn_timing"]
    _assert_valid_turn_timing(tt, transport="http", event="bump")
    assert tt["db_queries"] >= 2
    assert tt["db_ms"] > 0.0
    assert tt["retained_kb"] > 0.0
    # Plain POST without echoed render digest falls back to full HTML with reason.
    assert tt["fallback_reason"] in ("digest_miss", "first_render")


# ---------------------------------------------------------------------------
# 2. Slow-turn highlights: N+1 spike, large state, full-HTML fallback reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_n_plus_one_large_state_and_full_html_fallback_highlights():
    with override_settings(DEBUG=True, DJUST_CONFIG={}):
        page = await sync_to_async(open_live_page)("/flamebar/")
        live = await page.connect(timeout=30)
        try:
            f_n1 = await live.send_event("trigger_n_plus_one")
            f_big = await live.send_event("trigger_large_state")
            f_html = await live.send_event("trigger_force_html")
        finally:
            await live.disconnect()

    tt_n1 = f_n1["_debug"]["turn_timing"]
    assert tt_n1["n_plus_one"] >= 5
    assert any(h["kind"] == "n_plus_one" for h in tt_n1["highlights"])
    # Ensure no raw SQL values leaked into the timing payload.
    assert "item-0" not in json.dumps(tt_n1)

    tt_big = f_big["_debug"]["turn_timing"]
    assert tt_big["state_bytes"] >= 40_000
    assert tt_big["retained_kb"] > 35.0
    assert any(h["kind"] == "large_state" for h in tt_big["highlights"])

    tt_html = f_html["_debug"]["turn_timing"]
    assert tt_html["fallback_reason"] == "force_full_html"
    assert tt_html["patch_bytes"] == 0
    assert tt_html["html_bytes"] > 0
    assert any(h["kind"] == "full_html_fallback" for h in tt_html["highlights"])


def test_http_fallback_force_full_html_reason():
    with override_settings(DEBUG=True, DJUST_CONFIG={}):
        client = Client()
        client.get("/flamebar/")
        resp = client.post(
            "/flamebar/",
            data=json.dumps({"event": "trigger_force_html", "params": {}}),
            content_type="application/json",
            headers={"X-Djust-Event": "trigger_force_html"},
        )
        assert resp.status_code == 200
        tt = resp.json()["_debug"]["turn_timing"]

    assert tt["fallback_reason"] == "force_full_html"
    assert any(h["kind"] == "full_html_fallback" for h in tt["highlights"])


# ---------------------------------------------------------------------------
# 3. Zero overhead when DEBUG=False and tracing=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_overhead_when_debug_false_and_tracing_false_ws_sse_http():
    with override_settings(DEBUG=False, DJUST_CONFIG={}):
        assert not tracing.enabled()
        assert not tracing.debug_panel_tracing()
        for transport in ("ws", "sse", "http"):
            assert tracing.turn_scope(turns.Turn("event", transport)) is None

        # WebSocket
        page = await sync_to_async(open_live_page)("/flamebar/")
        live = await page.connect(timeout=30)
        try:
            ws_frame = await live.send_event("bump")
        finally:
            await live.disconnect()
        assert "_debug" not in ws_frame
        assert "timing" not in ws_frame
        assert "performance" not in ws_frame

        # SSE
        sse_page = await sync_to_async(open_live_page)("/flamebar/")
        sse_live = await sse_page.connect_sse(timeout=30)
        try:
            sse_frame = await sse_live.send_event("bump")
        finally:
            await sse_live.close()
        assert "_debug" not in sse_frame
        assert "timing" not in sse_frame

        # HTTP fallback
        def _http_post():
            client = Client()
            client.get("/flamebar/")
            return client.post(
                "/flamebar/",
                data=json.dumps({"event": "bump", "params": {}}),
                content_type="application/json",
                headers={"X-Djust-Event": "bump"},
            )

        http_resp = await sync_to_async(_http_post)()
        assert http_resp.status_code == 200
        assert "Server-Timing" not in http_resp
        http_body = http_resp.json()
        assert "_debug" not in http_body
        assert "timing" not in http_body


@pytest.mark.asyncio
async def test_zero_overhead_when_debug_panel_disabled_and_tracing_false():
    with override_settings(DEBUG=True, DJUST_CONFIG={"debug_panel": False}):
        assert not tracing.enabled()
        assert not tracing.debug_panel_tracing()
        assert tracing.turn_scope(turns.Turn("event", "ws")) is None

        page = await sync_to_async(open_live_page)("/flamebar/")
        live = await page.connect(timeout=30)
        try:
            ws_frame = await live.send_event("bump")
        finally:
            await live.disconnect()
        assert "_debug" not in ws_frame


@pytest.mark.asyncio
async def test_coexists_with_tracing_enabled_under_debug():
    with override_settings(DEBUG=True, DJUST_CONFIG={"tracing": True}):
        assert tracing.enabled()
        assert tracing.debug_panel_tracing()

        def _http_post():
            client = Client()
            client.get("/flamebar/")
            return client.post(
                "/flamebar/",
                data=json.dumps({"event": "bump", "params": {}}),
                content_type="application/json",
                headers={"X-Djust-Event": "bump"},
            )

        resp = await sync_to_async(_http_post)()
        assert resp.status_code == 200
        assert "Server-Timing" in resp
        tt = resp.json()["_debug"]["turn_timing"]
        _assert_valid_turn_timing(tt, transport="http", event="bump")
        assert tt["db_queries"] >= 2
