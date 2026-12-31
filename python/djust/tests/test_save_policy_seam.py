"""Save frequency, step 1: the seam where a socket turn's save is decided.

Every explicit turn over WebSocket and SSE saves through
``ViewRuntime.commit_explicit_turn``, which asks ``_save_policy.save_mode``
how. With the interval at 0 the answer is ``immediate``; unset, the interval
is 2 seconds (#4164) and a socket event is ``deferred``. These tests pin

* the set of call sites of ``commit_explicit_turn`` and that only it (and the
  flush) calls ``_save_explicit_root`` (derived from the source, so a new save path that
  bypasses the decision fails here);
* that both socket transports say they hold the view, and a transport that
  does not say is taken to hold nothing (its turns are never deferred);
* that an event turn asks the decision once, with its transport, over
  WebSocket and over SSE alike.
"""

from __future__ import annotations

import ast
import pathlib

import pytest
from django.urls import path as _path

import djust
from djust import LiveView
from djust._internal.state import save_policy as _save_policy
from djust.decorators import event_handler
from djust.runtime import SSESessionTransport, Transport, WSConsumerTransport
from djust.tests import _per_turn_harness as harness
from djust.tests import _save_frequency as sf

MODULE = __name__
PACKAGE = pathlib.Path(djust.__file__).parent

#: Where a turn's state reaches storage, by enclosing function. A new entry is
#: a new save path: decide its save mode in ``_save_policy`` before adding it.
COMMIT_CALL_SITES = frozenset(
    {
        ("runtime.py", "ViewRuntime._dispatch_event_render"),
        (
            "_internal/transport/runtime_children.py",
            "_RuntimeChildrenMixin._dispatch_single_event_body",
        ),
        (
            "_internal/transport/runtime_children.py",
            "_RuntimeChildrenMixin._dispatch_component_event",
        ),
        ("runtime.py", "ViewRuntime._dispatch_url_change_inner"),
        ("runtime.py", "ViewRuntime._schedule_explicit_catch_up.catch_up.complete"),
        (
            "_internal/transport/runtime_async.py",
            "_RuntimeAsyncMixin._execute_explicit_async_task.complete",
        ),
        ("_internal/transport/runtime_async.py", "_RuntimeAsyncMixin._send_server_turn"),
        # The commit of a consumer-owned background turn (tick, NOTIFY, a
        # push), shared by ``_render_background`` and the worker pool's
        # one-hop push turn (#4152).
        ("_internal/transport/ws_push.py", "_ConsumerPushMixin._commit_explicit_background_turn"),
    }
)


def _callers(attribute: str) -> list:
    """``(file, enclosing qualname)`` of every ``x.<attribute>(...)`` in the package."""
    found = []
    for source in sorted(PACKAGE.rglob("*.py")):
        if "tests" in source.relative_to(PACKAGE).parts:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        stack: list = []

        def visit(node: ast.AST) -> None:
            scoped = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            if scoped:
                stack.append(node.name)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == attribute
            ):
                found.append((str(source.relative_to(PACKAGE)), ".".join(stack)))
            for child in ast.iter_child_nodes(node):
                visit(child)
            if scoped:
                stack.pop()

        visit(tree)
    return found


def test_the_commit_call_sites_are_the_pinned_set():
    sites = _callers("commit_explicit_turn")
    assert len(sites) == len(set(sites)), "one call per function: %r" % sorted(sites)
    assert set(sites) == COMMIT_CALL_SITES


def test_only_the_commit_and_the_flush_call_the_root_save():
    """The commit (an immediate turn) and the flush (a deferred one's write,
    step 3) are the only writers of a socket view's state."""
    assert sorted(_callers("_save_explicit_root")) == [
        ("runtime.py", "ViewRuntime._flush_locked"),
        ("runtime.py", "ViewRuntime.commit_explicit_turn"),
    ]


def test_both_socket_transports_hold_the_view():
    assert WSConsumerTransport.holds_view is True
    assert SSESessionTransport.holds_view is True
    assert _save_policy.transport_holds_view(WSConsumerTransport(object()))


def test_a_transport_that_does_not_say_holds_nothing():
    class Partial:
        pass

    assert _save_policy.transport_holds_view(Partial()) is False
    # Truthy is not enough: only True says so.
    Partial.holds_view = 1
    assert _save_policy.transport_holds_view(Partial()) is False
    # The protocol's own default.
    assert Transport.holds_view.fget(object()) is False  # type: ignore[attr-defined]


def test_with_the_interval_at_zero_every_answer_is_immediate(settings):
    """``DJUST_STATE_SAVE_INTERVAL = 0``, whatever the view and turn."""
    settings.DJUST_STATE_SAVE_INTERVAL = 0
    for transport in (WSConsumerTransport(object()), object()):
        for source in ("event", "url_change", "async"):
            assert _save_policy.save_mode(object(), transport, source=source) == "immediate"
    assert _save_policy.MODES == {"immediate", "deferred"}


def test_unset_the_interval_is_two_seconds_and_a_socket_event_is_deferred(settings):
    """#4164: the default. A socket event of a view with no ``persist=`` field
    is deferred; a URL change, and a transport that does not hold the view
    (the HTTP fallback), are not."""
    if hasattr(settings, "DJUST_STATE_SAVE_INTERVAL"):
        del settings.DJUST_STATE_SAVE_INTERVAL
    assert _save_policy.DEFAULT_INTERVAL_S == 2.0
    assert _save_policy.state_save_interval() == 2.0
    ws = WSConsumerTransport(object())
    assert _save_policy.save_mode(object(), ws, source="event") == "deferred"
    assert _save_policy.save_mode(object(), ws, source="url_change") == "immediate"
    assert _save_policy.save_mode(object(), object(), source="event") == "immediate"


def test_the_default_is_read_as_zero_where_the_state_lifetime_is_too_short(settings):
    """Half of ``DJUST_SERVER_STATE_MAX_AGE`` bounds every interval: under 4
    seconds of lifetime the default is 0, without a warning (nothing was set)."""
    if hasattr(settings, "DJUST_STATE_SAVE_INTERVAL"):
        del settings.DJUST_STATE_SAVE_INTERVAL
    settings.DJUST_SERVER_STATE_MAX_AGE = 3
    _save_policy._WARNED.clear()
    assert _save_policy.state_save_interval() == 0.0
    assert _save_policy.SETTING not in _save_policy._WARNED


class SeamCounter(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root>n={{ count }}</div>"

    def mount(self, request, **kwargs):
        self.count = 0

    @event_handler()
    def inc(self, **kwargs):
        self.count += 1

    def get_context_data(self, **kwargs):
        return {"count": self.count}


urlpatterns = [_path(sf.PATH.strip("/") + "/", SeamCounter.as_view())]


@pytest.fixture
def asked(monkeypatch):
    calls = []
    real = _save_policy.save_mode

    def recording(view, transport, *, source, **kw):
        answer = real(view, transport, source=source, **kw)
        calls.append((type(view).__name__, type(transport).__name__, source, answer))
        return answer

    monkeypatch.setattr(_save_policy, "save_mode", recording)
    sf.one_tab(monkeypatch)
    return calls


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_websocket_event_asks_once_and_by_default_its_close_saves(asked):
    """With the default interval (#4164) the turn is deferred; the socket's
    close writes it."""
    key = await harness.new_session_key_async()
    with harness.ws_settings(MODULE):
        await sf.ws_run(SeamCounter, key, [("inc", None)])
    assert asked == [("SeamCounter", "WSConsumerTransport", "event", "deferred")]
    from asgiref.sync import sync_to_async

    envelope = await sync_to_async(sf.only_envelope)(key)
    assert envelope["values"]["count"] == 1


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_an_sse_event_asks_the_same_question(asked):
    from asgiref.sync import sync_to_async

    key = await harness.new_session_key_async()
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        await sf.sse_run(SeamCounter, key, [("inc", None)], MODULE)
    assert asked == [("SeamCounter", "SSESessionTransport", "event", "deferred")]
    # Deferred: the store still holds the mount's state (this helper drops the
    # SSE session without its close; the interval or the close would save).
    envelope = await sync_to_async(sf.only_envelope)(key)
    assert envelope["values"]["count"] == 0
