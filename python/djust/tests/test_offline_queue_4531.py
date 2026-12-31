"""Server-side & WebSocket tests for OfflineQueueMixin + @offline_safe (#4531)."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from channels.testing import WebsocketCommunicator
from django.test import RequestFactory

from djust import (
    LiveView,
    OfflineConflictError,
    OfflineConflictResolution,
    OfflineQueueMixin,
    event_handler,
    offline_safe,
    state,
)
from djust.websocket import LiveViewConsumer


class OfflineTodoView(OfflineQueueMixin, LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root dj-offline-queue>v={{ version }} count={{ count }} items={{ items_text }}</div>"

    version = state(1)
    count = state(0)
    items_text = state("")

    def mount(self, request, **kwargs):
        super().mount(request, **kwargs)
        self._conflict_calls: List[Dict[str, Any]] = []
        self._merge_mode: str = "reject"

    def get_offline_version(self) -> int:
        return int(self.version)

    @offline_safe
    @event_handler
    def add_item(self, title: str, priority: int = 1) -> None:
        if title == "FORCE_CONFLICT":
            raise OfflineConflictError("row_deleted")
        entry = f"{title}:{priority}"
        self.items_text = f"{self.items_text},{entry}".strip(",")
        self.count += 1
        self.version += 1

    @event_handler
    @offline_safe
    def increment(self, delta: int = 1) -> None:
        self.count += delta
        self.version += 1

    @event_handler
    def unsafe_delete_all(self) -> None:
        # NOT decorated with @offline_safe — must NEVER replay from offline queue!
        self.count = 0
        self.items_text = ""

    def handle_offline_conflict(
        self,
        *,
        event: str,
        params: Dict[str, Any],
        base_version: Any,
        current_version: Any,
        mutation_id: str,
        reason: str = "version_mismatch",
    ):
        self._conflict_calls.append(
            {
                "event": event,
                "params": params,
                "base_version": base_version,
                "current_version": current_version,
                "mutation_id": mutation_id,
                "reason": reason,
            }
        )
        if self._merge_mode == "merge":
            merged = {**params, "title": f"{params.get('title', '')}[merged]"}
            return {"action": OfflineConflictResolution.APPLY, "params": merged}
        if self._merge_mode == "retry":
            return OfflineConflictResolution.RETRY
        if self._merge_mode == "apply":
            return OfflineConflictResolution.APPLY
        return OfflineConflictResolution.REJECT


def _make_view() -> OfflineTodoView:
    v = OfflineTodoView()
    req = RequestFactory().get("/")
    v.request = req
    v.pushed: List[tuple[str, Dict[str, Any]]] = []
    v.push_event = lambda ev, payload=None: v.pushed.append((ev, payload or {}))
    v.mount(req)
    return v


def test_offline_safe_decorator_stacking_and_allowlist():
    v = _make_view()
    allowed = v.get_offline_safe_events()
    assert "add_item" in allowed
    assert "increment" in allowed
    assert "unsafe_delete_all" not in allowed
    assert any(ev == "offline_queue:config" for ev, _ in v.pushed)
    ctx = v.get_context_data()
    assert ctx["offline_queue_config"] == {"events": ["add_item", "increment"], "version": 1}


def test_offline_replay_typed_coercion_and_idempotency():
    v = _make_view()
    v.pushed.clear()

    # Coerces priority="3" -> int 3 via djust.validation
    v.offline_replay(
        mutation_id="mut-1",
        event="add_item",
        params={"title": "Buy milk", "priority": "3"},
        base_version=1,
        queued_at=100.0,
    )
    assert v.count == 1
    assert v.items_text == "Buy milk:3"
    assert v.version == 2
    assert v.pushed[-1] == (
        "offline_queue:ack",
        {"mutation_id": "mut-1", "event": "add_item", "status": "applied", "version": 2},
    )

    # Duplicate replay of mut-1 is idempotent (handler NOT re-executed)
    v.pushed.clear()
    v.offline_replay(
        mutation_id="mut-1",
        event="add_item",
        params={"title": "Buy milk", "priority": "3"},
        base_version=1,
        queued_at=100.0,
    )
    assert v.count == 1
    assert v.version == 2
    assert v.pushed[-1] == (
        "offline_queue:ack",
        {"mutation_id": "mut-1", "event": "add_item", "status": "duplicate", "version": 2},
    )


def test_offline_replay_blocks_non_allowlisted_and_invalid_typed_params():
    v = _make_view()
    v.count = 5
    v.pushed.clear()

    # Non-allowlisted event fails closed with rollback
    v.offline_replay(mutation_id="mut-bad", event="unsafe_delete_all", params={}, base_version=1)
    assert v.count == 5
    assert v.pushed[-1][0] == "offline_queue:conflict"
    assert v.pushed[-1][1]["reason"] == "event_not_allowed"
    assert v.pushed[-1][1]["action"] == "rollback"

    # Invalid typed parameter ("not-an-int" for priority: int) fails validation -> rollback
    v.pushed.clear()
    v.offline_replay(
        mutation_id="mut-type",
        event="add_item",
        params={"title": "Bad", "priority": "not-an-int"},
        base_version=1,
    )
    assert v.count == 5
    assert v.pushed[-1][0] == "offline_queue:conflict"
    assert v.pushed[-1][1]["reason"] == "validation_error"


def test_offline_replay_conflict_callback_reject_merge_retry_and_handler_conflict():
    v = _make_view()
    v.version = 5  # Server advanced while client was offline at base_version=1
    v.pushed.clear()

    # 1. Default reject -> triggers client optimistic rollback
    v.offline_replay(
        mutation_id="mut-c1",
        event="add_item",
        params={"title": "Draft", "priority": 2},
        base_version=1,
    )
    assert v.count == 0
    assert len(v._conflict_calls) == 1
    assert v._conflict_calls[0]["base_version"] == 1
    assert v._conflict_calls[0]["current_version"] == 5
    assert v.pushed[-1][0] == "offline_queue:conflict"
    assert v.pushed[-1][1]["action"] == "rollback"

    # 2. Custom merge callback -> applies merged payload
    v._merge_mode = "merge"
    v.pushed.clear()
    v.offline_replay(
        mutation_id="mut-c2",
        event="add_item",
        params={"title": "Draft", "priority": 2},
        base_version=1,
    )
    assert v.count == 1
    assert v.items_text == "Draft[merged]:2"
    assert v.pushed[-1][0] == "offline_queue:ack"

    # 3. Retry callback -> leaves queued on client
    v._merge_mode = "retry"
    v.pushed.clear()
    v.offline_replay(
        mutation_id="mut-c3",
        event="increment",
        params={"delta": 2},
        base_version=1,
    )
    assert v.count == 1
    assert v.pushed[-1][0] == "offline_queue:retry"

    # 4. Handler explicitly raising OfflineConflictError invokes callback
    v._merge_mode = "reject"
    v.pushed.clear()
    v.offline_replay(
        mutation_id="mut-c4",
        event="add_item",
        params={"title": "FORCE_CONFLICT"},
        base_version=v.version,
    )
    assert v.pushed[-1][0] == "offline_queue:conflict"
    assert v.pushed[-1][1]["reason"] == "row_deleted"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_offline_replay_end_to_end_over_websocket(settings):
    from asgiref.sync import sync_to_async
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.sessions.backends.db import SessionStore

    view_path = f"{OfflineTodoView.__module__}.{OfflineTodoView.__qualname__}"
    settings.LIVEVIEW_ALLOWED_MODULES = [OfflineTodoView.__module__]

    def _new_session_key():
        s = SessionStore()
        s.create()
        return s.session_key

    session_key = await sync_to_async(_new_session_key)()
    communicator = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/live/")
    communicator.scope["session"] = SessionStore(session_key)
    communicator.scope["user"] = AnonymousUser()
    connected, _ = await communicator.connect()
    assert connected
    try:
        # Consume connect frame
        conn_msg = await communicator.receive_json_from()
        assert conn_msg["type"] == "connect"

        # Mount view -> receives mount frame + offline_queue:config push_event effect
        await communicator.send_json_to(
            {"type": "mount", "protocol": 2, "view": view_path, "url": "/"}
        )
        mount_msg = await communicator.receive_json_from()
        assert mount_msg["type"] == "mount", mount_msg
        assert "v=1 count=0" in mount_msg.get("html", "")

        def _extract_push_events(frame: Dict[str, Any]) -> List[Dict[str, Any]]:
            events: List[Dict[str, Any]] = []
            for p in frame.get("push_events") or []:
                events.append(p)
            for eff in frame.get("effects") or []:
                if eff.get("kind") == "push_event":
                    events.append(eff)
            return events

        # Mount pushes offline_queue:config via effects frame
        cfg_frame = await communicator.receive_json_from()
        cfg_events = [
            e for e in _extract_push_events(cfg_frame) if e.get("event") == "offline_queue:config"
        ]
        assert len(cfg_events) == 1, cfg_frame
        assert cfg_events[0]["payload"]["events"] == ["add_item", "increment"]
        assert cfg_events[0]["payload"]["version"] == 1

        # Replay queued offline mutation over live WebSocket
        await communicator.send_json_to(
            {
                "type": "event",
                "event": "offline_replay",
                "params": {
                    "mutation_id": "ws-mut-1",
                    "event": "add_item",
                    "params": {"title": "SyncedItem", "priority": 4},
                    "base_version": 1,
                    "queued_at": 1.0,
                },
            }
        )
        reply = await communicator.receive_json_from()
        assert reply["type"] in ("patch", "html_update", "noop", "render")
        ack = [e for e in _extract_push_events(reply) if e.get("event") == "offline_queue:ack"]
        assert len(ack) == 1, reply
        assert ack[0]["payload"]["mutation_id"] == "ws-mut-1"
        assert ack[0]["payload"]["version"] == 2

        # Replay a stale mutation (base_version=1 when server is at v=2) -> conflict rollback
        await communicator.send_json_to(
            {
                "type": "event",
                "event": "offline_replay",
                "params": {
                    "mutation_id": "ws-mut-2",
                    "event": "add_item",
                    "params": {"title": "StaleItem"},
                    "base_version": 1,
                    "queued_at": 2.0,
                },
            }
        )
        reply2 = await communicator.receive_json_from()
        conflict = [
            e for e in _extract_push_events(reply2) if e.get("event") == "offline_queue:conflict"
        ]
        assert len(conflict) == 1, reply2
        assert conflict[0]["payload"]["mutation_id"] == "ws-mut-2"
        assert conflict[0]["payload"]["action"] == "rollback"
    finally:
        await communicator.disconnect()
