"""#4401: a page's first socket does not write the session at mount.

A restoring socket mount wrote its holder record at once (one session write
per mount). For the page's first connection, while no connection has recorded
a holder of the tab, the record now rides on the socket's first save, which
the holder rule still checks: of two first connections of one page (a
duplicated browser tab), the first to save holds the tab and the other is
refused. A reconnect, or a mount once a record is stored, writes at once.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest
from asgiref.sync import sync_to_async

from djust._internal.state import save_policy as _save_policy
from djust.tests import _per_turn_harness as harness
from djust.tests import _save_frequency as sf
from djust.tests.test_holder_fence import (  # noqa: F401 — the module's fixtures and URLconf
    DB,
    MODULE,
    _counting_saves,
    _each,
    _get,
    _reply_or_error,
    _restored_count,
    urlpatterns,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]


@pytest.fixture
def claims(monkeypatch):
    """Takers claim the tab (a view whose saves may be deferred)."""
    monkeypatch.setattr(_save_policy, "holder_claims", lambda view: True)


async def _connect(key: str, **extra: Any) -> Any:
    from channels.testing import WebsocketCommunicator

    from djust.websocket import LiveViewConsumer

    comm = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/")
    comm.scope["session"] = await sync_to_async(import_module(DB).SessionStore)(key)
    from django.contrib.auth.models import AnonymousUser

    comm.scope["user"] = AnonymousUser()
    connected, _ = await comm.connect()
    assert connected
    await comm.receive_json_from()
    frame = {"type": "mount", "view": f"{MODULE}.FenceCounter", "url": sf.PATH, "tab": sf.TAB}
    frame.update(extra)
    await comm.send_json_to(frame)
    answer = await comm.receive_json_from()
    assert answer["type"] == "mount", answer
    return comm


def _holder_records(key: str) -> dict:
    session = import_module(DB).SessionStore(key)
    return {k: v for k, v in session.load().items() if k.startswith("_djust_hold_")}


async def test_the_first_socket_after_its_page_writes_nothing_at_mount(claims, monkeypatch):
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        key = await sync_to_async(_get)(DB)
        count = _counting_saves(monkeypatch)
        socket = await _connect(key)
        try:
            mount_saves = count["n"]
            assert await sync_to_async(_holder_records)(key) == {}
            reply = await _reply_or_error(socket, "set_to", {"value": 3})
        finally:
            await socket.disconnect()
        records = await sync_to_async(_holder_records)(key)
        restored = await sync_to_async(_restored_count)(DB, key)
    assert mount_saves == 0
    assert reply["type"] != "error", reply
    assert len(records) == 1  # recorded by the first save
    assert restored == 3


@pytest.mark.parametrize(
    "extra", [{"reconnect": True}, {"state_serial": 1}], ids=["reconnect", "serial"]
)
async def test_a_reconnect_still_writes_its_record_at_mount(claims, monkeypatch, extra):
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        key = await sync_to_async(_get)(DB)
        count = _counting_saves(monkeypatch)
        socket = await _connect(key, **extra)
        await socket.disconnect()
        records = await sync_to_async(_holder_records)(key)
    assert count["n"] >= 1
    assert len(records) == 1


async def test_a_first_socket_writes_at_mount_once_a_record_is_stored(claims, monkeypatch):
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        key = await sync_to_async(_get)(DB)
        earlier = await _connect(key, reconnect=True)  # records a holder
        await earlier.disconnect()
        count = _counting_saves(monkeypatch)
        socket = await _connect(key)
        await socket.disconnect()
    assert count["n"] == 1


async def test_of_two_first_sockets_of_one_page_the_first_to_save_holds(claims):
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        key = await sync_to_async(_get)(DB)
        first = await _connect(key)
        duplicate = await _connect(key)  # a duplicated browser tab: same page, same tab id
        try:
            kept = await _reply_or_error(duplicate, "set_to", {"value": 2})
            refused = await _reply_or_error(first, "set_to", {"value": 1})
        finally:
            await first.disconnect()
            await duplicate.disconnect()
        restored = await sync_to_async(_restored_count)(DB, key)
    assert kept["type"] != "error", kept
    assert refused.get("code") == "state_error", refused
    assert restored == 2


async def test_without_claims_nothing_changes(monkeypatch):
    monkeypatch.setattr(_save_policy, "holder_claims", lambda view: False)
    with harness.ws_settings(MODULE, ROOT_URLCONF=MODULE):
        key = await sync_to_async(_get)(DB)
        count = _counting_saves(monkeypatch)
        socket = await _connect(key)
        await socket.disconnect()
    assert count["n"] == 0
