"""Regression tests for #2664 — in-place mutation of LiveView state must re-render.

The djust.org kanban demo mutated ``self.kanban_columns[col].append(card)``
in place. Two seams hid the change:

1. ``_snapshot_assigns`` fingerprinted a dict by ``(id, len, keys)`` only, so
   an append into one of its VALUE lists left ``pre == post`` and the event
   auto-skipped (``noop`` frame).
2. When something else DID change (the demo bumped a ``_kanban_version``
   counter), the render ran but ``_sync_state_to_rust`` compared the
   container by VALUE against ``_prev_context_containers[key]`` — which was
   the SAME object (mutation-after-capture aliasing, #1039) — so the mutated
   dict was never re-sent, Rust diffed the stale snapshot against itself and
   the frame carried ``patches: []``.

Both are driven here through a real ``WebsocketCommunicator`` → ``LiveViewConsumer``
→ ``ViewRuntime.dispatch_event`` round-trip (#1466: no HTTP proxy, no mocked
session). The fix is one shared structural fingerprint
(``djust.change_detection.deep_fingerprint``) used by every change-detection
path.
"""

from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async

from djust import LiveView, state
from djust.decorators import action, event_handler
from djust.tests._frames import frame_matches, legacy_type


class _KanbanView(LiveView):
    """The djust.org kanban shape: a dict of lists mutated in place."""

    exposure_policy = "explicit"
    kanban_columns = state(
        default_factory=lambda: {
            "todo": [{"id": 1, "title": "Write tests"}, {"id": 2, "title": "Fix bug"}],
            "done": [],
        }
    )
    template = (
        '<div dj-view="djust.tests.test_in_place_mutation_2664._KanbanView" dj-id="0">'
        "{% for col, cards in kanban_columns.items %}"
        '<ul id="col-{{ col }}">{% for c in cards %}<li>{{ c.title }}</li>{% endfor %}</ul>'
        "{% endfor %}"
        "</div>"
    )

    def mount(self, request, **kwargs):
        self.kanban_columns = {
            "todo": [{"id": 1, "title": "Write tests"}, {"id": 2, "title": "Fix bug"}],
            "done": [],
        }
        self._kanban_version = 0

    def get_context_data(self, **kwargs):
        return {"kanban_columns": self.kanban_columns}

    @event_handler()
    def move_card(self, card_id: int = 0, target: str = "", **kwargs):
        # The issue's handler, verbatim in shape: in-place remove + append.
        for _col, cards in self.kanban_columns.items():
            card = next((c for c in cards if c["id"] == card_id), None)
            if card:
                cards.remove(card)
                self.kanban_columns[target].append(card)
                break

    @event_handler()
    def move_card_versioned(self, card_id: int = 0, target: str = "", **kwargs):
        # Same mutation plus the demo's version counter: the render RUNS but
        # the stale-alias comparison in _sync_state_to_rust dropped the dict.
        self.move_card(card_id=card_id, target=target)
        self._kanban_version += 1


async def _receive_until(communicator, wanted_types, *, tries=6, timeout=30):
    last = None
    for _ in range(tries):
        last = await communicator.receive_json_from(timeout=timeout)
        if frame_matches(last, wanted_types):
            return last
    return last


async def _mounted_communicator():
    pytest.importorskip("channels")
    from channels.testing import WebsocketCommunicator
    from django.contrib.sessions.backends.db import SessionStore

    from djust.websocket import LiveViewConsumer

    def _create_session():
        s = SessionStore()
        s.create()
        return s.session_key

    session_key = await sync_to_async(_create_session)()

    class _ScopeSession:
        def __init__(self, key):
            self.session_key = key

    communicator = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/")
    communicator.scope["session"] = _ScopeSession(session_key)
    connected, _ = await communicator.connect()
    assert connected
    await communicator.receive_json_from()  # connect frame
    await communicator.send_json_to(
        {"type": "mount", "view": f"{__name__}._KanbanView", "url": "/kanban/"}
    )
    mount_resp = await _receive_until(communicator, {"mount"})
    assert mount_resp.get("type") == "mount", mount_resp
    return communicator


def _frame_updates_dom(frame) -> bool:
    if legacy_type(frame) == "patch":
        return bool(frame.get("patches"))
    if legacy_type(frame) == "html_update":
        return "Write tests" in (frame.get("html") or "")
    return False


@pytest.mark.django_db
@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["move_card", "move_card_versioned"])
async def test_in_place_mutation_reaches_the_browser(event):
    """An in-place ``dict[list].append`` must produce a DOM update frame with
    content — not ``noop`` (seam 1) and not ``patches: []`` (seam 2)."""
    from django.test import override_settings

    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        communicator = await _mounted_communicator()
        await communicator.send_json_to(
            {
                "type": "event",
                "event": event,
                "params": {"card_id": 1, "target": "done"},
                "ref": 1,
            }
        )
        frame = await _receive_until(communicator, {"patch", "html_update", "noop"})
        assert _frame_updates_dom(frame), (
            f"{event}: in-place mutation of kanban_columns must reach the client as a "
            f"non-empty patch/html_update; got {frame!r} (#2664)"
        )
        await communicator.disconnect()


class _ReviewView(LiveView):
    """#2682 review items 1 + 2: an ``@action`` whose only effect is recording
    an error (``_action_state`` is template-visible), and a tuple holding a
    mutable item (tuples must be walked like every other container)."""

    exposure_policy = "explicit"
    tup = state(([1],))
    template = (
        '<div dj-view="djust.tests.test_in_place_mutation_2664._ReviewView" dj-id="0">'
        "<p>err={{ create_thing.error }}</p>"
        "<p>tup={% for x in tup.0 %}{{ x }},{% endfor %}</p>"
        "</div>"
    )

    # No get_context_data override: the ``_action_state`` splat lives in
    # ContextMixin.get_context_data, which an override would bypass.
    def mount(self, request, **kwargs):
        self.tup = ([1],)

    @action
    def create_thing(self, **kwargs):
        raise ValueError("nope")  # recorded into _action_state, no self.* change

    @event_handler()
    def grow_tuple_item(self, **kwargs):
        self.tup[0].append(2)  # in-place mutation INSIDE a tuple


async def _mounted(view_name, url):
    pytest.importorskip("channels")
    from channels.testing import WebsocketCommunicator
    from django.contrib.sessions.backends.db import SessionStore

    from djust.websocket import LiveViewConsumer

    def _create_session():
        s = SessionStore()
        s.create()
        return s.session_key

    session_key = await sync_to_async(_create_session)()

    class _ScopeSession:
        def __init__(self, key):
            self.session_key = key

    communicator = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/")
    communicator.scope["session"] = _ScopeSession(session_key)
    connected, _ = await communicator.connect()
    assert connected
    await communicator.receive_json_from()
    await communicator.send_json_to({"type": "mount", "view": view_name, "url": url})
    mount_resp = await _receive_until(communicator, {"mount"})
    assert mount_resp.get("type") == "mount", mount_resp
    return communicator


def _dom_changed(frame, marker) -> bool:
    if legacy_type(frame) == "patch":
        return bool(frame.get("patches"))
    if legacy_type(frame) == "html_update":
        return marker in (frame.get("html") or "")
    return False


@pytest.mark.django_db
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, marker",
    [("create_thing", "err=nope"), ("grow_tuple_item", "tup=1,2,")],
)
async def test_action_error_and_tuple_item_mutation_reach_the_browser(event, marker):
    """Item 1: an action that only records an error must re-render (regressed
    when ``_action_state`` was wrongly excluded from the snapshot). Item 2: a
    list inside a tuple mutated in place must re-render (tuples were an
    identity leaf in ``_snapshot_assigns`` while the other three paths walked
    them — the drift this PR claims to retire)."""
    from django.test import override_settings

    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        communicator = await _mounted(f"{__name__}._ReviewView", "/review/")
        await communicator.send_json_to({"type": "event", "event": event, "params": {}, "ref": 1})
        frame = await _receive_until(communicator, {"patch", "html_update", "noop"})
        assert _dom_changed(frame, marker), f"{event}: expected a DOM update, got {frame!r}"
        await communicator.disconnect()


class _DirtyView(LiveView):
    """#2682 re-review: ``mark_clean()`` alone must re-render ``{{ is_dirty }}``
    without ``_snapshot_assigns`` walking the (excluded) ``_dirty_baseline``."""

    exposure_policy = "explicit"
    n = state(0)
    template = (
        '<div dj-view="djust.tests.test_in_place_mutation_2664._DirtyView" dj-id="0">'
        "<p>dirty={{ dirty }}</p><p>n={{ n }}</p></div>"
    )

    def mount(self, request, **kwargs):
        self.n = 0

    def get_context_data(self, **kwargs):
        # ``is_dirty`` is a framework-derived property that ContextMixin skips
        # on purpose; a view exposes it explicitly, as a user would.
        return {**super().get_context_data(**kwargs), "dirty": self.is_dirty}

    @event_handler()
    def bump(self, **kwargs):
        self.n += 1  # is_dirty -> True

    @event_handler()
    def clean(self, **kwargs):
        self.mark_clean()  # is_dirty -> False; NO public attr changes


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_mark_clean_only_handler_re_renders_is_dirty():
    from django.test import override_settings

    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        communicator = await _mounted(f"{__name__}._DirtyView", "/dirty/")
        await communicator.send_json_to({"type": "event", "event": "bump", "params": {}, "ref": 1})
        frame = await _receive_until(communicator, {"patch", "html_update", "noop"})
        assert _dom_changed(frame, "dirty=True"), frame
        await communicator.send_json_to({"type": "event", "event": "clean", "params": {}, "ref": 2})
        frame = await _receive_until(communicator, {"patch", "html_update", "noop"})
        assert _dom_changed(frame, "dirty=False"), (
            f"mark_clean()-only handler must re-render is_dirty, got {frame!r}"
        )
        await communicator.disconnect()


def test_snapshot_never_walks_dirty_baseline():
    """Structural pin: the baseline is the fingerprint of every public attr;
    walking it per event is the 7.6x regression the re-review measured."""
    from djust.websocket import _snapshot_assigns

    view = _DirtyView()
    view.n = 0
    view.rows = [{"i": i} for i in range(50)]
    view._capture_dirty_baseline()
    snapshot = _snapshot_assigns(view)
    assert "_dirty_baseline" not in snapshot
    assert snapshot["_dirty_baseline_version"] == 1
    view.mark_clean()
    assert _snapshot_assigns(view)["_dirty_baseline_version"] == 2


def test_all_change_detection_paths_share_one_fingerprint():
    """#1646 pin: every path that decides "did this value change?" must call the
    ONE structural fingerprint, so no path can drift back to an aliasing compare."""
    import importlib
    import inspect

    modules = [
        importlib.import_module(name)
        for name in (
            "djust.live_view",
            "djust.decorators",
            "djust.websocket",
            "djust.mixins.rust_bridge",
        )
    ]
    import djust._internal.transport.ws_helpers as ws_helpers

    rust_bridge = modules[-1]
    for module in modules:
        src = inspect.getsource(module)
        if module.__name__ == "djust.websocket":
            src = src + "\n" + inspect.getsource(ws_helpers)
        # ``deep_digest`` is ``deep_fingerprint`` plus the digest kept (#3998).
        assert "deep_fingerprint(" in src or "deep_digest(" in src, (
            f"{module.__name__} must use deep_fingerprint"
        )
    assert "_prev_context_containers" not in inspect.getsource(rust_bridge), (
        "rust_bridge must not keep an aliased container for value comparison (#1039)"
    )
