#!/usr/bin/env python3
"""Real-browser check of a LiveView served as an MCP App (``djust.mcp.apps``).

Plays the part of an AI chat client: fetches the app's page over MCP, shows it
as the MCP Apps specification says a web host must (a sandbox proxy on another
origin, the specification's default Content-Security-Policy, and an inner
iframe with ``sandbox="allow-scripts"``, so an opaque origin) and forwards its
``tools/call`` requests to the server. Checked:

* the unchanged client mounts with the tool's arguments, and clicks, a typed
  ``dj-model`` field, a form submit and background work patch the page;
* the page makes no network request and violates no policy;
* the host's theme reaches the page, and its size and links reach the host;
* a lost tool call makes the client reconnect and mount again;
* teardown disconnects the view on the server.

Self-contained: builds a project in a temp directory and serves it::

    pip install playwright && playwright install chromium
    DJUST_SERVER_PYTHON=.venv/bin/python python tests/playwright/test_mcp_app.py

``CHROMIUM_EXECUTABLE`` optionally points at a Chromium binary, and
``SHOTS_DIR`` at a directory for screenshots. ``MCP_APP_HOST_JS`` replaces the
host below with another script that defines ``startHost``, for example a bundle
around ``AppBridge`` of ``@modelcontextprotocol/ext-apps``. Exits 0 on success,
non-zero with the failures. Not part of the CI suite (see README.md).
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

PROJECT = {
    "mcpapp/__init__.py": "",
    "mcpapp/settings.py": """
        from pathlib import Path
        BASE_DIR = Path(__file__).resolve().parent.parent
        SECRET_KEY = "x"
        ALLOWED_HOSTS = ["shop.example"]
        INSTALLED_APPS = [
            "django.contrib.auth", "django.contrib.contenttypes",
            "django.contrib.sessions", "django.contrib.staticfiles",
            "channels", "djust", "mcpapp",
        ]
        ROOT_URLCONF = "mcpapp.urls"
        DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db"}}
        STATIC_URL = "/static/"
        CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
        DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
    """,
    "mcpapp/urls.py": "urlpatterns = []",
    "mcpapp/static/mcpapp/app.css": """
        body { font: 14px system-ui; margin: 0; padding: 12px; }
        #count { color: rgb(1, 2, 3); }
    """,
    "mcpapp/static/mcpapp/badge.svg": """
        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="#2563eb"/></svg>
    """,
    "mcpapp/views.py": '''
        import time
        from pathlib import Path

        from djust import LiveView, state
        from djust.decorators import event_handler
        from djust.mcp.apps import agent_action

        LOG = Path(__file__).with_name("log")

        class Board(LiveView):
            template = """
            <div dj-root>
              <h1>{{ who }}</h1>
              <img id="badge" src="/static/mcpapp/badge.svg" width="16" height="16" alt="badge">
              <span id="count">{{ count }}</span> <button id="add" dj-click="add">+</button>
              <a id="tab-details" href="?tab=details" dj-patch>Details</a> <span id="tab">{{ tab }}</span>
              <input id="q" dj-model="query"><span id="echo">{{ query }}</span>
              <form dj-submit="save"><input id="name" name="name"><button id="save">Save</button></form>
              <ul>{% for item in items %}<li>{{ item }}</li>{% endfor %}</ul>
              <button id="work" dj-click="work">Work</button><b id="status">{{ status }}</b>
              <a id="out" href="https://djust.org/">djust</a>
            </div>
            """
            mcp_context_fields = ("who", "count", "tab")
            who = state("")
            count = state(0)
            tab = state("main")
            query = state("")
            items = state(default_factory=list)
            status = state("idle")
            allowed_model_fields = ["query"]

            def mount(self, request, who: str = "nobody", **kwargs):
                self.who = who

            def handle_params(self, params, uri):
                if "tab" in params:
                    self.tab = params["tab"]

            @event_handler()
            def add(self):
                self.count += 1

            @agent_action(scope="click", description="Reset the board counter.")
            @event_handler()
            def reset_count(self):
                self.count = 0

            @event_handler()
            def save(self, name: str = ""):
                self.items = [*self.items, name]

            @event_handler()
            def work(self):
                self.status = "working"
                self.start_async(self._work)

            def _work(self):
                time.sleep(0.6)
                self.status = "finished"

            def disconnected(self):
                with LOG.open("a") as log:
                    log.write("%s\\n" % self.count)
    ''',
    "serve.py": """
        import os, sys
        os.environ["DJANGO_SETTINGS_MODULE"] = "mcpapp.settings"
        import django
        django.setup()
        from django.core.management import call_command
        call_command("migrate", verbosity=0)
        from starlette.responses import FileResponse
        from djust.mcp._sdk import load_sdk
        from djust.mcp.apps import add_live_view

        # Stateless: no HTTP request outlives its tool call, the views do.
        # Version 2 of the MCP package takes the transport's options in run().
        Server = load_sdk().Server
        options = dict(port=int(sys.argv[1]), stateless_http=True, json_response=True)
        old = Server.__name__ == "FastMCP"
        server = Server("shop", **(options if old else {}))
        add_live_view(server, "mcpapp.views.Board", name="show_board", title="Board",
                      description="Show the board.", stylesheets=["mcpapp/app.css"])

        @server.custom_route("/{name}", methods=["GET"])
        async def page(request):
            return FileResponse(request.path_params["name"])

        server.run(transport="streamable-http", **({} if old else options))
    """,
    "host.html": """
        <!doctype html><title>Host</title><link rel="icon" href="data:,">
        <body><script src="host.js"></script></body>
    """,
}

# The least a host does. Records what the app sent in ``window.seen``.
HOST_JS = """
let last = 0;
async function rpc(method, params) {
  if (window.loseNextCall && method === 'tools/call') {
    window.loseNextCall = false;
    throw new Error('lost');
  }
  const reply = await fetch('/mcp', {
    method: 'POST',
    headers: {'content-type': 'application/json', accept: 'application/json, text/event-stream'},
    body: JSON.stringify({jsonrpc: '2.0', id: ++last, method, params}),
  }).then(r => r.json());
  if (reply.error) throw new Error(reply.error.message);
  return reply.result;
}
async function startHost(sandbox, tool, args) {
  window.seen = {links: [], sizes: [], calls: [], contexts: [], messages: []};
  const tools = (await rpc('tools/list', {})).tools;
  const uri = tools.find(t => t.name === tool)._meta.ui.resourceUri;
  const page = (await rpc('resources/read', {uri})).contents[0];
  const frame = document.createElement('iframe');
  frame.style.cssText = 'width:600px;height:400px';
  const post = message => frame.contentWindow.postMessage({jsonrpc: '2.0', ...message}, '*');
  window.callModelTool = (name, toolArgs) => rpc('tools/call', {name, arguments: toolArgs});
  window.notifyResourceUpdated = streamUri =>
    post({method: 'notifications/resources/updated', params: {uri: streamUri}});
  window.teardown = () => new Promise(done => {
    window.tornDown = done;
    post({id: 'teardown', method: 'ui/resource-teardown', params: {reason: 'closed'}});
  });
  addEventListener('message', async ({source, data}) => {
    if (source !== frame.contentWindow) return;
    const {id, method, params} = data;
    if (method === 'ui/notifications/sandbox-proxy-ready') {
      post({method: 'ui/notifications/sandbox-resource-ready', params: {html: page.text}});
    } else if (method === 'ui/initialize') {
      post({id, result: {protocolVersion: '2026-01-26', hostInfo: {name: 'test', version: '1'},
        hostCapabilities: {serverTools: {}, openLinks: {}},
        hostContext: {theme: 'dark', styles: {variables: {'--color-text-primary': 'red'}}}}});
    } else if (method === 'ui/notifications/initialized') {
      post({method: 'ui/notifications/tool-input', params: {arguments: args}});
      post({method: 'ui/notifications/tool-result', params: await rpc('tools/call', {name: tool, arguments: args})});
    } else if (method === 'tools/call') {
      seen.calls.push(params);
      const target = tools.find(t => t.name === params.name);
      if (!(target._meta.ui.visibility || ['app']).includes('app')) throw new Error('not callable by the app');
      try { post({id, result: await rpc(method, params)}); }
      catch (error) { post({id, error: {code: -32000, message: error.message}}); }
    } else if (method === 'ui/open-link') {
      seen.links.push(params.url);
      post({id, result: {}});
    } else if (method === 'ui/update-model-context') {
      seen.contexts.push(params);
      post({id, result: {}});
    } else if (method === 'ui/message') {
      seen.messages.push(params);
      post({id, result: {}});
    } else if (method === 'ui/notifications/size-changed') {
      seen.sizes.push(params);
    } else if (id === 'teardown') {
      window.tornDown(true);
    }
  });
  frame.src = sandbox;
  document.body.append(frame);
}
"""

# The specification's default policy, for an app that declares no origin.
CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self' data:; connect-src 'none'; frame-src 'none'; "
    "object-src 'none'; base-uri 'self'"
)
SANDBOX = b"""<!doctype html><link rel="icon" href="data:,"><style>iframe{border:0;width:100%;height:380px}</style>
<body><script>
let inner;
addEventListener('message', ({source, data}) => {
  if (source === parent) {
    if (data.method === 'ui/notifications/sandbox-resource-ready') {
      inner = document.createElement('iframe');
      inner.setAttribute('sandbox', 'allow-scripts');
      inner.srcdoc = data.params.html;
      document.body.append(inner);
    } else inner.contentWindow.postMessage(data, '*');
  } else if (inner && source === inner.contentWindow) parent.postMessage(data, '*');
});
parent.postMessage({jsonrpc: '2.0', method: 'ui/notifications/sandbox-proxy-ready', params: {}}, '*');
</script></body>"""


class Sandbox(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(SANDBOX)

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    failures = []

    def check(label, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + label + (f": {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(label)

    root = Path(tempfile.mkdtemp(prefix="mcp-app-"))
    for name, source in PROJECT.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).strip() + "\n")
    other_host = os.environ.get("MCP_APP_HOST_JS")
    (root / "host.js").write_text(Path(other_host).read_text() if other_host else HOST_JS)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]),
    }
    server = subprocess.Popen(
        [
            os.path.abspath(os.environ.get("DJUST_SERVER_PYTHON", sys.executable)),
            "serve.py",
            str(port),
        ],
        cwd=root,
        env=env,
    )
    sandbox = ThreadingHTTPServer(("127.0.0.1", 0), Sandbox)
    threading.Thread(target=sandbox.serve_forever, daemon=True).start()
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(base + "/host.html", timeout=1)
                break
            except OSError:
                time.sleep(0.2)
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
            page = browser.new_page()
            page.set_default_timeout(5000)
            console, requests = [], []
            page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: console.append(str(e)))
            page.on("request", lambda r: requests.append((r.frame.url, r.url)))
            page.goto(base + "/host.html")
            page.evaluate(
                "([url, args]) => startHost(url, 'show_board', args)",
                [f"http://127.0.0.1:{sandbox.server_port}/", {"who": "Ada"}],
            )
            app = page.frame_locator("iframe").frame_locator("iframe")

            def expect(label, selector, text, timeout=8000):
                target = app.locator(selector)
                try:
                    target.filter(has_text=text).first.wait_for(timeout=timeout)
                    check(label, True)
                except Exception:  # noqa: BLE001 - reported as a failure
                    seen = target.all_inner_texts()
                    check(label, False, f"{selector} shows {seen}, not {text!r}")

            def shot(name):
                if os.environ.get("SHOTS_DIR"):
                    page.screenshot(path=os.path.join(os.environ["SHOTS_DIR"], name + ".png"))

            expect("mounts with the tool's arguments", "h1", "Ada")
            took = page.frames[-1].evaluate(
                """() => new Promise(done => {
                    const start = performance.now();
                    new MutationObserver(() => done(performance.now() - start)).observe(
                        document.querySelector('#count'), {childList: true, characterData: true, subtree: true});
                    document.querySelector('#add').click();
                })"""
            )
            expect("a click patches the page", "#count", "1")
            print("     click to patch: %.0f ms" % took)
            for _ in range(5):
                app.locator("#add").click(no_wait_after=True)
            expect("quick clicks are all applied", "#count", "6")
            app.locator("#q").press_sequentially("late")
            app.locator("#name").fill("First")
            app.locator("#save").click()
            expect("a form submits", "li", "First")
            # The typed value itself triggers no render; the submit's render shows it.
            expect("a dj-model field reached the server", "#echo", "late")
            app.locator("#work").click()
            expect("the loading state shows", "#status", "working")
            expect("background work arrives", "#status", "finished")
            shot("mcp-app")

            inner = page.frames[-1]
            look = inner.evaluate(
                "() => [document.documentElement.dataset.theme,"
                " getComputedStyle(document.documentElement).getPropertyValue('--color-text-primary'),"
                " getComputedStyle(document.querySelector('#count')).color, self.origin]"
            )
            check(
                "host theme, inlined CSS, opaque origin",
                look == ["dark", "red", "rgb(1, 2, 3)", "null"],
                look,
            )
            badge = inner.evaluate(
                "() => { const img = document.querySelector('#badge');"
                " return [img && img.src.startsWith('data:image/svg+xml;base64,'),"
                " Boolean(img && img.complete && img.naturalWidth > 0)]; }"
            )
            check(
                "relative /static/ image automatically inlined as data URI",
                badge == [True, True],
                badge,
            )
            app.locator("#tab-details").click()
            expect("dj-patch updates params inside opaque origin", "#tab", "details")
            app.locator("#out").click()
            page.wait_for_timeout(200)
            seen = page.evaluate("() => window.seen")
            check(
                "a link opens through the host",
                seen["links"] == ["https://djust.org/"],
                seen["links"],
            )
            check(
                "the host learns the page's size",
                bool(seen["sizes"]) and seen["sizes"][-1]["height"] > 100,
                seen["sizes"],
            )
            check(
                "bidirectional model context reaches the host",
                bool(seen["contexts"])
                and seen["contexts"][-1].get("structuredContent")
                == {"who": "Ada", "count": 6, "tab": "details"},
                seen["contexts"],
            )
            check("no console error or policy violation", not console, console)
            allowed = (base, f"http://127.0.0.1:{sandbox.server_port}/", "data:", "about:")
            strays = [r for r in requests if not r[1].startswith(allowed) or r[0] == "about:srcdoc"]
            check("the page makes no request", not strays, strays)
            idle = len(seen["calls"])
            page.wait_for_timeout(1500)
            check("an idle page does not poll", page.evaluate("() => seen.calls.length") == idle)

            # Consent-gated @agent_action via resource update push + native <dialog>
            active_conn = next(
                c["arguments"]["connection"]
                for c in reversed(seen["calls"])
                if c.get("arguments", {}).get("connection")
            )
            act_res = page.evaluate(
                "([conn]) => callModelTool('show_board_act', "
                "{connection: conn, action: 'reset_count', reason: 'Reset counter'})",
                [active_conn],
            )
            act_body = json.loads(act_res["content"][0]["text"])
            check(
                "agent action requires consent before mutating view",
                act_body.get("status") == "consent_required",
                act_body,
            )
            page.evaluate(
                "([conn]) => notifyResourceUpdated('ui://djust/show_board/stream/' + conn)",
                [active_conn],
            )
            app.locator("dialog.djust-mcp-consent[open]").wait_for(timeout=5000)
            focused_deny = inner.evaluate(
                "() => document.activeElement && document.activeElement.getAttribute('value')"
            )
            check(
                "consent <dialog> opens with autofocused Deny button",
                focused_deny == "deny",
                focused_deny,
            )
            app.locator("dialog.djust-mcp-consent button[value='allow_once']").click()
            expect("approving agent action patches the live view", "#count", "0")
            app.locator("#add").click()
            expect("user interaction works after agent action", "#count", "1")
            check("no console error after dj-patch and consent dialog", not console, console)

            page.evaluate("() => { window.loseNextCall = true; }")
            app.locator("#add").click()
            expect("a lost call reconnects and mounts again", "#count", "0", timeout=15000)
            app.locator("#add").click()
            expect("the new connection works", "#count", "1")

            log = root / "mcpapp" / "log"
            before = log.read_text().split() if log.exists() else []
            check("teardown is answered", page.evaluate("() => teardown()") is True)
            for _ in range(50):
                after = log.read_text().split() if log.exists() else []
                if len(after) > len(before):
                    break
                time.sleep(0.1)
            check(
                "teardown disconnects the view",
                after[len(before) :] == ["1"],
                json.dumps([before, after]),
            )
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
        sandbox.shutdown()
    if failures:
        print(f"\n{len(failures)} failure(s): " + "; ".join(failures))
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
