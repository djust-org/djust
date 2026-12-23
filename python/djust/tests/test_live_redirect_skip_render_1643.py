"""Regression: live_redirect() from a state-unchanging sync handler must still
navigate the client (#1643).

The bug
-------

``live_redirect()`` queues a navigation command on the view
(``_pending_navigation``). The consumer flushes it to the client only via
``_flush_navigation()`` — called inside ``_send_update`` and the embedded-child
branch.

``handle_event`` (and the batched ``_dispatch_single_event``) auto-skip the
render when a handler reassigns no public attr (``pre_assigns == post_assigns``
→ ``skip_render = True``) and return via ``_send_noop`` after flushing
push_events / flash / page_metadata / pending_layout / deferred — but NOT
``_flush_navigation``. ``_send_noop`` sends only ``{"type": "noop"}``.

A handler that mutates an external model (DB row, cache) and calls
``live_redirect`` — without reassigning a public view attr — therefore hits the
skip branch: the queued ``live_redirect`` is never flushed and the browser URL
never changes. ``live_redirect`` is a navigation command, separate from assigns,
so it is invisible to the assign-based skip detection.

``LiveViewTestClient.assert_live_redirect`` checks the *view's* queue (populated
correctly), which is why existing tests missed this — the gap is the consumer
never flushing it. These tests drive the real ``handle_event`` and assert at the
sent-frame level.
"""

from __future__ import annotations

import inspect
from unittest.mock import MagicMock

import pytest

from djust import LiveView
from djust.decorators import event_handler
from djust.tests._frames import effects_of, legacy_type

# Module-level external side-effect marker (stands in for the reporter's DB
# write). Mutating this — not a view attr — keeps the handler from changing any
# public assign, so handle_event takes the auto-skip-render branch.
_EXTERNAL_STATE = {"done": False}


def _external_side_effect():
    _EXTERNAL_STATE["done"] = True


class _RedirectSkipView(LiveView):
    """Sync handler that changes NO public state, only redirects — hits the
    auto-skip-render branch."""

    exposure_policy = "explicit"
    template = '<div dj-view="djust.tests.x._RedirectSkipView" dj-id="0">confirm</div>'

    def mount(self, request, **kwargs):
        self.label = "confirm"

    @event_handler()
    def confirm_and_redirect(self, **kwargs):
        # Mirrors the reporter: an external side effect (DB write) + redirect,
        # setting NO view attribute, so handle_event's auto-skip-render fires.
        _external_side_effect()
        self.live_redirect("/done/")


class _RedirectAndChangeView(LiveView):
    """Control: handler changes public state AND redirects — takes the
    render/_send_update path, which already flushes navigation."""

    exposure_policy = "explicit"
    template = '<div dj-view="djust.tests.x._RedirectAndChangeView" dj-id="0">{{ label }}</div>'

    def mount(self, request, **kwargs):
        self.label = "confirm"

    def get_context_data(self, **kwargs):
        return {"label": self.label}

    @event_handler()
    def change_and_redirect(self, **kwargs):
        self.label = "changed"
        self.live_redirect("/done/")


async def _drive_event(view_cls, event_name):
    """Mount ``view_cls`` and dispatch one event through the REAL
    the consumer's ``_dispatch_runtime_owned``; return the list of frames the consumer
    sent. Only ``send_json`` (frame capture) and ``_rate_limiter`` (infra) are
    stubbed — the skip-render branch and ``_flush_navigation`` run for real."""
    from djust.tests._live_session import amount_on_consumer
    from djust.websocket import LiveViewConsumer

    consumer = LiveViewConsumer()
    sent = []

    async def _send_json(msg):
        sent.append(msg)

    consumer.send_json = _send_json
    # Mounted for real (its render is the baseline VDOM): an explicit view's
    # events are authorized against the session it was mounted on.
    view = await amount_on_consumer(consumer, f"{__name__}.{view_cls.__name__}")
    sent.clear()
    rl = MagicMock()
    rl.check.return_value = True
    consumer._rate_limiter = rl
    await consumer._dispatch_runtime_owned({"type": "event", "event": event_name, "params": {}})
    return view, sent


def _nav_frames(frames):
    return [f for f in effects_of(frames, "navigation") if f.get("action") == "live_redirect"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_live_redirect_from_state_unchanging_handler_emits_navigation_frame():
    """The reporter's case: a sync handler that changes no public state and
    calls live_redirect must still emit a navigation frame to the client."""
    view, frames = await _drive_event(_RedirectSkipView, "confirm_and_redirect")

    # The command is queued on the view (this part always worked)...
    # ...but the consumer must actually FLUSH it to the client.
    navs = _nav_frames(frames)
    assert navs, (
        "live_redirect from a state-unchanging handler emitted NO navigation "
        f"frame — the skip-render branch dropped it. Frames: "
        f"{[legacy_type(f) for f in frames]}"
    )
    assert navs[0].get("path") == "/done/", navs
    # And the queue must have been drained (not left dangling).
    assert not getattr(view, "_pending_navigation", []), (
        "navigation queue should be drained after flush"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_state_changing_handler_with_live_redirect_still_navigates():
    """Control: a handler that ALSO changes public state still navigates (the
    _send_update path already flushes navigation). Guards against a fix that
    only patches one path."""
    _view, frames = await _drive_event(_RedirectAndChangeView, "change_and_redirect")
    navs = _nav_frames(frames)
    assert navs, (
        f"state-changing handler must still navigate. Frames: {[legacy_type(f) for f in frames]}"
    )
    assert navs[0].get("path") == "/done/", navs


#: The calls that drain a turn's queued effects (#3658): the effects-only flush,
#: or a frame send that carries them in its ``effects``.
TURN_END_DRAINS = (
    "_flush_all_pending",
    "_send_update",
    "_send_noop",
    "_send_render",
    "_send_tick_render",
)


def test_turn_end_paths_use_single_flush_helper():
    """Source-pin the DRY consolidation (#1643): every turn-end path flushes via
    the single ``_flush_all_pending`` helper rather than a hand-copied subset, so
    no path can silently drop queued navigation/accessibility/i18n. The original
    bug was that ~9 sites copied the 5-flush prelude and several omitted the
    navigation/accessibility/i18n suffix.

    #1907 THE FLIP: WS events now route through ``ViewRuntime.dispatch_event``
    (the bespoke ``_handle_event_inner`` is deleted), so the EVENT turn-end flush
    moved to the runtime. The WS-only turn-end paths that remain (tick / push /
    notify / async / the deferred-activity re-dispatcher) are pinned here; the
    runtime's event + skip-render turn-end paths are pinned in the runtime block
    below — together they cover every turn-end drain (#1646)."""
    import djust.runtime as rt_mod
    import djust.websocket as ws_mod

    # WS-only turn-end paths (no runtime equivalent — server_push / db_notify are
    # the WS tick/broadcast loops; _run_async_work + _dispatch_single_event run on
    # the consumer).
    # ADR-044: each of these is now a turn wrapper; the body it runs is pinned.
    for name in (
        "_dispatch_single_event_body",
        # server_push's apply + render + flush body lives in the turn helper
        # shared with the deferred-push drain (#3001).
        "_run_server_push_turn_body",
        # db_notify routes to each listening view (#3252); the per-view body
        # does the apply + render + flush.
        "_db_notify_locked",
        # The worker pool's one-hop tick and db_notify turns (#4166).
        "_run_db_notify_turn_offloaded",
        "_run_tick_turn_offloaded",
        "_run_async_work_body",
    ):
        src = inspect.getsource(getattr(ws_mod.LiveViewConsumer, name))
        # #3658: a render or ack frame carries the turn's effects itself
        # (``_send_update`` / ``_send_noop`` / ``_send_render``), so either drain counts.
        assert any(drain in src for drain in TURN_END_DRAINS), (
            f"{name} (WS) must flush via _flush_all_pending so queued navigation/"
            f"i18n/accessibility commands aren't dropped (#1643)."
        )

    # Runtime turn-end paths (THE FLIP, #1907): the event RENDER drain lives in
    # _render_and_send; the SKIP-RENDER (noop) drain lives in _dispatch_event_render
    # — both must call _flush_all_pending so a state-unchanging handler that queues
    # navigation (live_redirect) still emits its navigation frame (#1646 / #1643).
    for name in ("_render_and_send", "_dispatch_event_render"):
        src = inspect.getsource(getattr(rt_mod.ViewRuntime, name))
        assert any(drain in src for drain in TURN_END_DRAINS), (
            f"{name} (runtime) must flush via _flush_all_pending so the WS event "
            f"path (now routed through the runtime) doesn't drop queued "
            f"navigation/i18n/accessibility commands (#1907 / #1643)."
        )


def test_flush_all_pending_covers_every_side_effect():
    """The helper must flush ALL queued side-effects — push_events, flash,
    page_metadata, pending_layout, deferred, navigation —
    so consolidating onto it can never drop one a hand-copied block included."""
    import djust.websocket as ws_mod

    src = inspect.getsource(ws_mod.LiveViewConsumer._flush_all_pending)
    # #3658: one queue (CommandsMixin) holds every effect kind; ``_send_effects``
    # drains all of it, and ``_finish_turn_effects`` runs the deferred callbacks.
    assert "self._send_effects(" in src, "_flush_all_pending must drain the effect queue"
    assert "self._finish_turn_effects()" in src, "_flush_all_pending must run defer() callbacks"
