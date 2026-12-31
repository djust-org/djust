#!/usr/bin/env python3
"""Real-browser Playwright E2E tests for GA-17 (#4531):

1. Presence-aware record locking on ``LiveUpdateView`` (``RecordLockMixin``):
   - Opens two isolated Chromium contexts (Alice and Bob) on the same
     ``LiveUpdateView`` record in ``exclusive`` mode.
   - Verifies Bob immediately sees ``"Alice is editing this record (read-only)"``
     inside an accessible ``role="alert"`` banner and a disabled submit button.
   - Verifies Bob can click ``"Take over editing"`` (``dj-click="take_over_lock"``),
     which live-updates Alice's open tab over WebSocket to read-only while
     unlocking Bob's form, and Bob's form submission persists to the database.
   - Verifies closing Bob's tab automatically releases the lock and live-updates
     Alice's open tab so she regains edit control.

2. IndexedDB offline mutation queue + optimistic rollback + conflict callback:
   - Loads an ``OfflineQueueMixin`` + ``@offline_safe`` view with ``dj-offline-queue``
     and an optimistic ``data-dj-local`` toggle button.
   - Takes the Chromium context offline (``context.set_offline(True)``), clicks
     optimistic + typed mutations, verifies the optimistic UI state stays held
     while offline and the mutations persist inside real Chromium IndexedDB
     (``djust_offline_queue``).
   - Brings the context back online, verifies FIFO reconnect replay drains
     IndexedDB and persists server state.
   - Repeats offline while the server advances its version independently, then
     reconnects and verifies ``handle_offline_conflict`` triggers
     ``offline_queue:conflict``, rolls back the optimistic DOM attribute, and
     fires ``djust:offline-conflict``.

Self-contained: spins up its own ephemeral Django + Channels uvicorn ASGI
server on a free loopback port and uses headless Chromium/Chrome.

Run directly::

    python tests/playwright/test_collab_offline_4531.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

REPO = Path(__file__).resolve().parents[2]
STATIC_DJUST = REPO / "python" / "djust" / "static" / "djust"

# ---------------------------------------------------------------------------
# Self-contained ephemeral Django + Channels ASGI app run in a subprocess
# ---------------------------------------------------------------------------

_SERVER_SCRIPT = r'''
import os
import sys
from pathlib import Path

repo = Path(sys.argv[1])
db_path = sys.argv[2]
port = int(sys.argv[3])
static_djust = str(repo / "python" / "djust" / "static" / "djust")

sys.path.insert(0, str(repo / "python"))

import django
from django.conf import settings

settings.configure(
    BASE_DIR=repo,
    DEBUG=True,
    SECRET_KEY="playwright-collab-offline-test-secret",
    ALLOWED_HOSTS=["*"],
    ROOT_URLCONF=__name__,
    INSTALLED_APPS=[
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "channels",
        "djust",
    ],
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
    ],
    DATABASES={
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_path,
        }
    },
    TEMPLATES=[
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                ]
            },
        }
    ],
    CHANNEL_LAYERS={
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    },
    STATIC_URL="/static/",
    DJUST_ALLOW_MISSING_ORIGIN=True,
    LIVEVIEW_ALLOWED_MODULES=[__name__, "djust"],
    DJUST_CONFIG={
        "PRESENCE_BACKEND": "memory",
        "client_bundle": "core",
    },
)

django.setup()

from django.contrib.auth import get_user_model, login
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.http import HttpResponse, JsonResponse
from django.urls import path, re_path
from django.views.static import serve

call_command("migrate", verbosity=0)

User = get_user_model()
alice = User.objects.create_user(
    username="alice", first_name="Alice", password="pw"
)
bob = User.objects.create_user(
    username="bob", first_name="Bob", password="pw"
)
group = Group.objects.create(name="Initial Squad")

from django import forms
from djust import (
    LiveView,
    OfflineConflictResolution,
    OfflineQueueMixin,
    RecordLockMixin,
    event_handler,
    offline_safe,
    state,
)
from djust.generic import LiveUpdateView
from djust.websocket import LiveViewConsumer
from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application


class GroupForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ["name"]


class GroupEditView(RecordLockMixin, LiveUpdateView):
    model = Group
    form_class = GroupForm
    record_lock_mode = "exclusive"
    allow_lock_takeover = True
    saved_message = "Squad saved."

    def has_object_permission(self, request, obj):
        return bool(getattr(request.user, "is_authenticated", False))


# Shared server-side board state so an external edit can bump version while offline.
_BOARD = {
    "version": 1,
    "flagged": False,
    "notes": [],
}


class OfflineBoardView(OfflineQueueMixin, LiveView):
    exposure_policy = "explicit"
    template = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Offline Board</title></head>
<body>
<main dj-root dj-offline-queue="toggle_flag,add_note" data-dj-local='{"flagged": {% if flagged %}true{% else %}false{% endif %}}'>
    <h1>Offline Board</h1>
    <p id="server-version">{{ version }}</p>
    <p id="server-flagged">{% if flagged %}yes{% else %}no{% endif %}</p>
    <p id="server-notes">{{ notes_text }}</p>
    <span id="pending-badge" data-dj-offline-queue-count>0</span>
    <button id="flag-btn"
            type="button"
            data-dj-local-bind='{"aria-pressed": "flagged"}'
            aria-pressed="{% if flagged %}true{% else %}false{% endif %}"
            dj-click="toggle_flag">Toggle Flag</button>
    <button id="note-btn"
            type="button"
            dj-click="add_note('offline-note')">Add Note</button>
</main>
</body>
</html>"""

    version = state(1)
    flagged = state(False)
    notes_text = state("")

    def _sync_from_board(self):
        self.version = int(_BOARD["version"])
        self.flagged = bool(_BOARD["flagged"])
        self.notes_text = ",".join(_BOARD["notes"])

    def mount(self, request, **kwargs):
        self._sync_from_board()
        super().mount(request, **kwargs)

    def get_offline_version(self) -> int:
        return int(_BOARD["version"])

    @offline_safe
    @event_handler
    def toggle_flag(self) -> None:
        _BOARD["flagged"] = not _BOARD["flagged"]
        _BOARD["version"] += 1
        self._sync_from_board()

    @offline_safe
    @event_handler
    def add_note(self, text: str = "note") -> None:
        _BOARD["notes"].append(text)
        _BOARD["version"] += 1
        self._sync_from_board()

    def handle_offline_conflict(
        self,
        *,
        event,
        params,
        base_version,
        current_version,
        mutation_id,
        reason="version_mismatch",
    ):
        self._sync_from_board()
        return OfflineConflictResolution.REJECT


def login_as(request, username):
    user = User.objects.get(username=username)
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session.save()
    return JsonResponse({"logged_in": user.username, "group_pk": group.pk})


def group_state(request, pk):
    g = Group.objects.get(pk=pk)
    return JsonResponse({"pk": g.pk, "name": g.name})


def bump_board_version(request):
    _BOARD["version"] += 10
    _BOARD["notes"].append("remote-edit")
    return JsonResponse(_BOARD)


def health(request):
    return HttpResponse("ok")


urlpatterns = [
    path("health/", health),
    path("login/<str:username>/", login_as),
    path("group/<int:pk>/state/", group_state),
    path("edit/<int:pk>/", GroupEditView.as_view(), name="group-edit"),
    path("offline-board/", OfflineBoardView.as_view(), name="offline-board"),
    path("offline-board/bump/", bump_board_version),
    re_path(r"^static/djust/(?P<path>.*)$", serve, {"document_root": static_djust}),
]

application = ProtocolTypeRouter(
    {
        "http": get_asgi_application(),
        "websocket": AuthMiddlewareStack(
            URLRouter([path("ws/live/", LiveViewConsumer.as_asgi())])
        ),
    }
)

import uvicorn

uvicorn.run(application, host="127.0.0.1", port=port, log_level="warning")
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_health(base_url: str, proc: subprocess.Popen[str], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(
                f"Ephemeral ASGI server exited early ({proc.returncode}):\n{out}\n{err}"
            )
        try:
            with urllib.request.urlopen(f"{base_url}/health/", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise TimeoutError(
        f"Ephemeral ASGI server at {base_url} did not become ready within {timeout}s"
    )


async def _launch_browser(p):
    # Prefer system Chrome when available (avoids needing playwright browser download),
    # otherwise fall back to Playwright's bundled Chromium.
    chrome_app = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if chrome_app.is_file():
        return await p.chromium.launch(headless=True, executable_path=str(chrome_app))
    return await p.chromium.launch(headless=True)


async def _wait_ws_mounted(page, timeout: int = 10000) -> None:
    await page.wait_for_function(
        """() => {
            const dj = window.djust;
            return !!(dj && dj.liveViewInstance && dj.liveViewInstance.viewMounted);
        }""",
        timeout=timeout,
    )


async def _run_record_lock_scenario(browser, base_url: str) -> None:
    print("Scenario 1: RecordLockMixin exclusive presence locking (Alice & Bob)")
    ctx_a = await browser.new_context()
    ctx_b = await browser.new_context()
    page_a = await ctx_a.new_page()
    page_b = await ctx_b.new_page()
    errors: list[str] = []
    for label, pg in (("alice", page_a), ("bob", page_b)):
        pg.on("pageerror", lambda exc, who=label: errors.append(f"{who} pageerror: {exc}"))

    try:
        # Log in both users in isolated browser contexts
        resp_a = await page_a.goto(f"{base_url}/login/alice/")
        assert resp_a is not None and resp_a.status == 200
        info = json.loads(await page_a.locator("body").inner_text())
        group_pk = info["group_pk"]

        resp_b = await page_b.goto(f"{base_url}/login/bob/")
        assert resp_b is not None and resp_b.status == 200

        edit_url = f"{base_url}/edit/{group_pk}/"

        # 1. Alice opens the record first -> holds the exclusive lock.
        await page_a.goto(edit_url)
        await _wait_ws_mounted(page_a)
        assert await page_a.locator(".dj-record-lock-banner").count() == 0
        assert await page_a.locator('button[type="submit"]').is_disabled() is False

        # 2. Bob opens the same record -> sees accessible read-only alert + disabled submit.
        await page_b.goto(edit_url)
        await _wait_ws_mounted(page_b)

        bob_banner = page_b.locator('.dj-record-lock-banner[role="alert"]')
        await bob_banner.wait_for(state="visible", timeout=5000)
        bob_text = await bob_banner.inner_text()
        assert "Alice is editing this record (read-only)" in bob_text, bob_text
        assert await page_b.locator('button[type="submit"]').is_disabled() is True

        # Alice's tab live-updates to note Bob is viewing while Alice holds lock.
        alice_status = page_a.locator('.dj-record-lock-banner[role="status"]')
        await alice_status.wait_for(state="visible", timeout=5000)
        assert "Bob" in await alice_status.inner_text()
        assert await page_a.locator('button[type="submit"]').is_disabled() is False

        # 3. Bob clicks "Take over editing" -> Bob unlocks, Alice live-locks.
        await page_b.locator('button[dj-click="take_over_lock"]').click()
        await page_b.wait_for_function(
            """() => {
                const btn = document.querySelector('button[type="submit"]');
                return !!(btn && !btn.disabled);
            }""",
            timeout=5000,
        )
        alice_alert = page_a.locator('.dj-record-lock-banner[role="alert"]')
        await alice_alert.wait_for(state="visible", timeout=5000)
        assert "Bob is editing this record (read-only)" in await alice_alert.inner_text()
        assert await page_a.locator('button[type="submit"]').is_disabled() is True

        # 4. Bob edits the record name and submits -> persists to SQLite DB.
        name_input = page_b.locator('input[name="name"]')
        await name_input.fill("Platform Engineering")
        await page_b.locator('button[type="submit"]').click()
        await page_b.locator(".dj-generic-success").wait_for(state="visible", timeout=5000)

        with urllib.request.urlopen(f"{base_url}/group/{group_pk}/state/", timeout=3.0) as r:
            saved = json.loads(r.read().decode("utf-8"))
        assert saved["name"] == "Platform Engineering", saved

        # 5. Bob closes his tab -> auto-releases lock -> Alice regains editing!
        await page_b.close()
        await page_a.wait_for_function(
            """() => {
                const btn = document.querySelector('button[type="submit"]');
                const alert = document.querySelector('.dj-record-lock-banner[role="alert"]');
                return !!(btn && !btn.disabled && !alert);
            }""",
            timeout=5000,
        )
        assert not errors, f"Browser page errors in Scenario 1: {errors}"
        print("  PASS: exclusive lock, live peer alerts, takeover, DB save, and auto-release")
    finally:
        await ctx_a.close()
        await ctx_b.close()


async def _idb_count(page) -> int:
    return int(
        await page.evaluate(
            """() => new Promise((resolve) => {
                const req = indexedDB.open('djust_offline_queue', 1);
                req.onupgradeneeded = (e) => {
                    const db = e.target.result;
                    if (!db.objectStoreNames.contains('mutations')) {
                        db.createObjectStore('mutations', { keyPath: 'seq', autoIncrement: true });
                    }
                };
                req.onsuccess = () => {
                    const db = req.result;
                    if (!db.objectStoreNames.contains('mutations')) {
                        db.close();
                        resolve(0);
                        return;
                    }
                    const tx = db.transaction(['mutations'], 'readonly');
                    const countReq = tx.objectStore('mutations').count();
                    countReq.onsuccess = () => { db.close(); resolve(countReq.result); };
                    countReq.onerror = () => { db.close(); resolve(-1); };
                };
                req.onerror = () => resolve(-1);
            })"""
        )
    )


async def _run_offline_queue_scenario(browser, base_url: str) -> None:
    print(
        "Scenario 2: IndexedDB offline mutation queue, optimistic hold, FIFO replay & conflict rollback"
    )
    ctx = await browser.new_context()
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"offline pageerror: {exc}"))

    try:
        await page.goto(f"{base_url}/offline-board/")
        await _wait_ws_mounted(page)

        # Wait for the lazily loaded offline-queue chunk + initial offline_queue:config push
        await page.wait_for_function(
            """() => {
                const oq = window.djust && window.djust.offlineQueue;
                return !!(oq && !oq._djustStub && oq.getBaseVersion() === 1);
            }""",
            timeout=8000,
        )

        # Wire a client click handler that applies the optimistic local write
        # paired with the toggle_flag event (same as dj-local / optimistic write).
        await page.evaluate(
            """() => {
                window.__offlineEvents = [];
                window.addEventListener('djust:offline-queued', (e) => window.__offlineEvents.push(['queued', e.detail]));
                window.addEventListener('djust:offline-synced', (e) => window.__offlineEvents.push(['synced', e.detail]));
                window.addEventListener('djust:offline-conflict', (e) => window.__offlineEvents.push(['conflict', e.detail]));
                window.__triggerOptimisticToggle = async () => {
                    const btn = document.getElementById('flag-btn');
                    const guess = window.djust._localBindings.write(
                        btn,
                        { key: 'flagged', optimistic: true },
                        true
                    );
                    const params = { _targetElement: btn };
                    if (guess) window.djust._localBindings.claim(params, [guess]);
                    await window.djust.handleEvent('toggle_flag', params);
                };
            }"""
        )

        # 1. Go offline in Chromium (both network & navigator.onLine)
        await ctx.set_offline(True)
        await page.evaluate("() => window.djust.offlineQueue.setForceOffline(true)")

        # Queue 2 mutations while offline: optimistic toggle_flag + typed add_note
        await page.evaluate("() => window.__triggerOptimisticToggle()")
        await page.locator("#note-btn").click()

        # Optimistic UI stays HELD while offline, badge=2, AND real IndexedDB holds 2 rows!
        await page.wait_for_function(
            "() => document.getElementById('pending-badge').textContent === '2'",
            timeout=5000,
        )
        assert await page.locator("#flag-btn").get_attribute("aria-pressed") == "true"
        assert await _idb_count(page) == 2

        # 2. Reconnect -> FIFO replay drains IndexedDB and updates server state to v=3!
        await ctx.set_offline(False)
        await page.evaluate(
            """() => {
                window.djust.offlineQueue.setForceOffline(false);
                window.dispatchEvent(new Event('online'));
            }"""
        )
        await page.wait_for_function(
            """() => document.getElementById('pending-badge').textContent === '0'
                && document.getElementById('server-version').textContent === '3'
                && document.getElementById('server-flagged').textContent === 'yes'
                && document.getElementById('server-notes').textContent.includes('offline-note')""",
            timeout=10000,
        )
        assert await _idb_count(page) == 0

        # 3. Conflict rollback: go offline, advance server version externally,
        #    queue a stale optimistic toggle (sets aria-pressed -> "false"), then reconnect!
        await ctx.set_offline(True)
        await page.evaluate("() => window.djust.offlineQueue.setForceOffline(true)")

        # Simulate another user editing the record on the server while this client is offline
        with urllib.request.urlopen(f"{base_url}/offline-board/bump/", timeout=3.0) as r:
            bumped = json.loads(r.read().decode("utf-8"))
        assert bumped["version"] == 13, bumped

        # Client optimistically toggles flag to false while offline (at stale base_version=3)
        await page.evaluate("() => window.__triggerOptimisticToggle()")
        await page.wait_for_function(
            "() => document.getElementById('pending-badge').textContent === '1'",
            timeout=5000,
        )
        assert await page.locator("#flag-btn").get_attribute("aria-pressed") == "false"
        assert await _idb_count(page) == 1

        # Reconnect -> server rejects stale mutation -> optimistic toggle rolls back to "true"!
        await ctx.set_offline(False)
        await page.evaluate(
            """() => {
                window.djust.offlineQueue.setForceOffline(false);
                window.dispatchEvent(new Event('online'));
            }"""
        )
        await page.wait_for_function(
            """() => {
                const conflicts = (window.__offlineEvents || []).filter((e) => e[0] === 'conflict');
                const btn = document.getElementById('flag-btn');
                return conflicts.length === 1
                    && document.getElementById('pending-badge').textContent === '0'
                    && btn.getAttribute('aria-pressed') === 'true';
            }""",
            timeout=10000,
        )
        assert await _idb_count(page) == 0
        assert not errors, f"Browser page errors in Scenario 2: {errors}"
        print(
            "  PASS: real IndexedDB persistence, optimistic hold, FIFO replay, and conflict rollback"
        )
    finally:
        await ctx.close()


async def main() -> None:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="djust-pw-4531-"))
    db_path = str(tmp_dir / "db.sqlite3")
    proc = subprocess.Popen(
        [sys.executable, "-c", _SERVER_SCRIPT, str(REPO), db_path, str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_health(base_url, proc)
        async with async_playwright() as p:
            browser = await _launch_browser(p)
            try:
                await _run_record_lock_scenario(browser, base_url)
                await _run_offline_queue_scenario(browser, base_url)
            finally:
                await browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
