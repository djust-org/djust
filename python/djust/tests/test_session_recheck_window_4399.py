"""#4399: a socket rereads its session for authorization at most once per window.

Every explicit event reread the session from the store (one ``SELECT`` per
event on the default backend). Now a socket reuses the session it read within
the last ``DJUST_CONFIG["session_recheck_interval"]`` seconds (5 by default).
A session deleted or given to another user meanwhile is still refused the
moment the turn would save it, and is never written back.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.contrib.sessions.backends.db import SessionStore

from djust import LiveView
from djust._internal.exposure import auth as _exposure_auth
from djust.tests.test_exposure_runtime import make_request, mount

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def staged(monkeypatch):
    """Views here are not registered through the contract checks."""
    monkeypatch.setattr(LiveView, "_validate_exposure_configuration", lambda self: None)


async def _socket(monkeypatch, interval):
    from djust.runtime import WSConsumerTransport

    monkeypatch.setattr(_exposure_auth, "session_recheck_interval", lambda: interval)
    request = await sync_to_async(make_request)()
    runtime, transport = await mount(request)
    adapter = WSConsumerTransport(SimpleNamespace())
    transport.explicit_event_request = adapter.explicit_event_request
    return request, runtime, transport


async def _event(runtime):
    await runtime.dispatch_event({"type": "event", "event": "increment", "params": {}})


async def test_events_within_the_window_reuse_the_session_read(staged, monkeypatch):
    request, runtime, _ = await _socket(monkeypatch, 5.0)
    await _event(runtime)  # reads the store, starts the window
    reads = []
    original = _exposure_auth.reload_request_session

    def counting(mounted):
        reads.append(mounted)
        return original(mounted)

    monkeypatch.setattr(_exposure_auth, "reload_request_session", counting)
    await _event(runtime)
    await _event(runtime)
    assert reads == []
    assert runtime.view_instance.count == 8


async def test_the_window_ends(staged, monkeypatch):
    import time

    request, runtime, _ = await _socket(monkeypatch, 5.0)
    await _event(runtime)
    reads = []
    original = _exposure_auth.reload_request_session
    monkeypatch.setattr(
        _exposure_auth,
        "reload_request_session",
        lambda mounted: reads.append(mounted) or original(mounted),
    )
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 6.0)
    await _event(runtime)
    assert len(reads) == 1


async def test_interval_zero_reads_every_event(staged, monkeypatch):
    request, runtime, _ = await _socket(monkeypatch, 0.0)
    await _event(runtime)
    reads = []
    original = _exposure_auth.reload_request_session
    monkeypatch.setattr(
        _exposure_auth,
        "reload_request_session",
        lambda mounted: reads.append(mounted) or original(mounted),
    )
    await _event(runtime)
    await _event(runtime)
    assert len(reads) == 2


async def test_a_logout_within_the_window_is_refused_at_the_save(staged, monkeypatch):
    request, runtime, transport = await _socket(monkeypatch, 5.0)
    await _event(runtime)
    view = runtime.view_instance
    key = request.session.session_key
    await sync_to_async(SessionStore(key).delete)()
    await _event(runtime)
    assert runtime.view_instance is None
    assert transport.closed_with == 4403
    # Never written back: the logged-out session stays gone.
    assert not await sync_to_async(SessionStore().exists)(key)
    assert view.count == 7  # the handler ran on the reused session; nothing was saved


async def test_the_setting_reads_liveview_config(settings):
    from djust.config import config

    assert config.get("session_recheck_interval") == 5
    assert _exposure_auth.session_recheck_interval() == 5.0
    settings.DJUST_CONFIG = {"session_recheck_interval": 0}
    assert _exposure_auth.session_recheck_interval() == 0.0
    settings.DJUST_CONFIG = {"session_recheck_interval": "soon"}
    assert _exposure_auth.session_recheck_interval() == 0.0
