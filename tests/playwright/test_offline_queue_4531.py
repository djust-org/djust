#!/usr/bin/env python3
"""The offline queue in a real browser (#4531), on its own small server.

    python tests/playwright/test_offline_queue_4531.py

Over WebSocket, SSE and HTTP: changes made offline survive a reload, are sent
in order when the browser is back, and a change queued once is applied once
with two tabs open. A handler that needs a permission refuses the change.
"""

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG: list = []


def serve(port: int) -> None:
    import django
    from django.conf import settings

    settings.configure(
        # Off: the page loads the minified client, as a deployed one does.
        DEBUG=False,
        SECRET_KEY="offline-queue-browser-test-key-4531",  # pragma: allowlist secret
        ALLOWED_HOSTS=["*"],
        ROOT_URLCONF="offline_urls",
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": os.path.join(tempfile.mkdtemp(), "db"),
            }
        },
        INSTALLED_APPS=[
            "django.contrib.contenttypes",
            "django.contrib.auth",
            "django.contrib.sessions",
            "django.contrib.staticfiles",
            "channels",
            "djust",
        ],
        MIDDLEWARE=[
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
        ],
        TEMPLATES=[{"BACKEND": "djust.template.backend.DjustTemplateBackend", "APP_DIRS": True}],
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
        STATIC_URL="/static/",
        LIVEVIEW_ALLOWED_MODULES=["offline_urls"],
    )
    django.setup()

    import types

    from channels.auth import AuthMiddlewareStack
    from channels.routing import ProtocolTypeRouter, URLRouter
    from django.contrib.auth import get_user_model, login
    from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
    from django.core.asgi import get_asgi_application
    from django.core.management import call_command
    from django.http import HttpResponse, JsonResponse
    from django.urls import include, path

    from djust import LiveView, OfflineQueueMixin, event_handler, offline_safe, state
    from djust.decorators import permission_required
    from djust.sse import sse_urlpatterns
    from djust.websocket import LiveViewConsumer

    call_command("migrate", verbosity=0)
    for name in ("ann", "bob"):
        get_user_model().objects.create_user(name)

    class Board(OfflineQueueMixin, LiveView):
        template = """
        <div dj-root>
          <div dj-offline-queue="{{ offline_queue }}">
            <p id="total">{{ total }}</p>
            <b data-dj-offline-queue-count>0</b>
            <button id="one" dj-click="add" dj-value-by="1">1</button>
            <button id="two" dj-click="add" dj-value-by="2">2</button>
            <button id="wipe" dj-click="wipe">wipe</button>
          </div>
        </div>"""

        changes = state(0)

        def get_offline_version(self):
            return len(LOG)

        def get_context_data(self, **kwargs):
            return super().get_context_data(total=sum(LOG), **kwargs)

        @offline_safe
        @event_handler
        def add(self, by: int = 0):
            LOG.append(by)
            self.changes = len(LOG)

        @offline_safe
        @permission_required("auth.delete_user")
        @event_handler
        def wipe(self):
            LOG.clear()

    Board.__module__ = "offline_urls"

    def enter(request, name):
        login(request, get_user_model().objects.get(username=name))
        return HttpResponse("ok")

    def log(request):
        answer = JsonResponse({"log": LOG})
        if "clear" in request.GET:
            LOG.clear()
        return answer

    urls = types.ModuleType("offline_urls")
    urls.Board = Board
    urls.urlpatterns = [
        path("board/", Board.as_view()),
        path("enter/<name>/", enter),
        path("log/", log),
        path("djust/", include(sse_urlpatterns)),
    ]
    sys.modules["offline_urls"] = urls

    import uvicorn

    sockets = URLRouter([path("ws/live/", LiveViewConsumer.as_asgi())])
    uvicorn.run(
        ProtocolTypeRouter(
            {
                "http": ASGIStaticFilesHandler(get_asgi_application()),
                "websocket": AuthMiddlewareStack(sockets),
            }
        ),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )


def check(transport: str, browser, base: str) -> None:
    from _transports import INIT

    def server_log(query=""):
        import json

        with urllib.request.urlopen(f"{base}/log/{query}") as answer:
            return json.load(answer)["log"]

    def soon(what, want):
        deadline = time.time() + 20
        while (got := what()) != want:
            assert time.time() < deadline, f"{transport}: {got!r}, expected {want!r}; {seen()}"
            page.wait_for_timeout(50)

    def open_page():
        opened = context.new_page()
        opened.add_init_script(
            "window.seen = []; for (const n of ['queued', 'synced', 'conflict'])"
            " window.addEventListener('djust:offline-' + n,"
            " (e) => window.seen.push(n + ':' + (e.detail.reason || e.detail.params.by)));"
        )
        opened.goto(f"{base}/board/")
        opened.wait_for_function("window.djust?.offlineQueue && window.djustInitialized")
        return opened

    def seen():
        return page.evaluate("window.seen")

    server_log("?clear=1")
    context = browser.new_context()
    context.set_default_timeout(15000)
    context.add_init_script(INIT[transport])
    page = context.new_page()
    page.goto(f"{base}/enter/ann/")
    page = open_page()
    page.click("#two")
    soon(server_log, [2])
    soon(lambda: page.inner_text("#total"), "2")

    # Offline: nothing leaves, the page counts, in the order of the clicks.
    context.set_offline(True)
    for button in ("#one", "#wipe", "#two"):
        page.click(button)
    soon(lambda: page.inner_text("[data-dj-offline-queue-count]"), "3")
    assert server_log() == [2]

    # The changes are in the browser's database, not in the page: the page
    # goes away, and two new ones open at once when the network is back.
    page.close()
    context.set_offline(False)
    page = open_page()
    other = open_page()
    soon(server_log, [2, 1, 2])
    soon(
        lambda: sorted(seen() + other.evaluate("window.seen")),
        ["conflict:permission_denied", "synced:1", "synced:2"],
    )
    page.wait_for_timeout(500)
    assert server_log() == [2, 1, 2], f"{transport}: applied twice"

    # Another user of this browser neither sees nor sends what ann queued.
    # (A fresh page: the other tab may have sent changes this one has not seen.)
    other.close()
    page.close()
    page = open_page()
    context.set_offline(True)
    page.click("#one")
    soon(lambda: page.evaluate("djust.offlineQueue.pending().then((p) => p.length)"), 1)
    page.close()
    context.set_offline(False)
    page = context.new_page()
    page.goto(f"{base}/enter/bob/")
    page = open_page()
    page.wait_for_timeout(2500)
    assert page.evaluate("djust.offlineQueue.pending().then((p) => p.length)") == 0
    assert server_log() == [2, 1, 2]
    page.goto(f"{base}/enter/ann/")
    page = open_page()
    soon(server_log, [2, 1, 2, 1])
    context.close()
    print(f"PASS {transport}")


def main() -> int:
    from playwright.sync_api import sync_playwright

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(ROOT / "python")}
    server = subprocess.Popen([sys.executable, __file__, "--serve", str(port)], env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"{base}/log/").close()
                break
            except OSError:
                time.sleep(0.25)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for transport in sys.argv[1:] or ("websocket", "sse", "http"):
                check(transport, browser, base)
            browser.close()
    finally:
        server.terminate()
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve(int(sys.argv[2]))
    else:
        sys.exit(main())
