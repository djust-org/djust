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
* what the model asks for runs only once the page's user approves it;
* files arrive whole, in calls of limited size;
* links and ``live_redirect`` move between the app's views;
* a lost tool call makes the client reconnect and mount again;
* teardown disconnects the view on the server.

Self-contained: builds a project in a temp directory and serves it::

    pip install playwright && playwright install chromium
    DJUST_SERVER_PYTHON=.venv/bin/python python tests/playwright/test_mcp_app.py

``CHROMIUM_EXECUTABLE`` optionally points at a Chromium binary, and
``SHOTS_DIR`` at a directory for screenshots. ``MCP_APP_HOST_JS`` replaces the
host below with another script that defines ``startHost``, for example a bundle
around ``AppBridge`` of ``@modelcontextprotocol/ext-apps``. ``MCP_APP_SERVERS=2``
runs two server processes that take the calls in turn, and at the end kills one
of them; ``MCP_APP_REDIS`` is the URL of the channel layer they share (without
one the view moves with each call, and background work is not checked). Exits 0 on success,
non-zero with the failures. Not part of the CI suite (see README.md).
"""

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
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
        import os
        if os.environ.get("MCP_APP_REDIS"):
            CHANNEL_LAYERS["default"] = {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [os.environ["MCP_APP_REDIS"]]},
            }
        DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
    """,
    "mcpapp/urls.py": """
        from django.urls import path
        from mcpapp import views

        urlpatterns = [
            path("orders/", views.Orders.as_view()),
            path("orders/<int:pk>/", views.Order.as_view()),
            path("staff/", views.Staff.as_view()),
        ]
    """,
    "mcpapp/static/mcpapp/app.css": """
        body { font: 14px system-ui; margin: 0; padding: 12px; }
        #count { color: rgb(1, 2, 3); background: url(logo.svg); }
    """,
    "mcpapp/static/mcpapp/logo.svg": """
        <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="12" cy="12" r="12"/></svg>
    """,
    "mcpapp/views.py": '''
        import hashlib
        import time
        from pathlib import Path

        from djust import LiveView, state
        from djust.decorators import event_handler
        from djust.uploads import UploadMixin

        LOG = Path(__file__).with_name("log")

        class Board(LiveView):
            template = """
            <div dj-root>
              <h1>{{ who }}</h1><img id="logo" src="/static/mcpapp/logo.svg" alt="">
              {% if items %}<img id="late" src="/static/mcpapp/logo.svg" alt="">{% endif %}
              <span id="count">{{ count }}</span> <button id="add" dj-click="add">+</button>
              <input id="q" dj-model="query"><span id="echo">{{ query }}</span>
              <form dj-submit="save"><input id="name" name="name"><button id="save">Save</button></form>
              <ul>{% for item in items %}<li>{{ item }}</li>{% endfor %}</ul>
              <button id="work" dj-click="work">Work</button><b id="status">{{ status }}</b>
              <a id="out" href="https://djust.org/">djust</a>
            </div>
            """
            who = state("")
            count = state(0)
            query = state("")
            items = state(default_factory=list)
            status = state("idle")
            allowed_model_fields = ["query"]

            def mount(self, request, who: str = "nobody", **kwargs):
                self.who = who

            @event_handler()
            def add(self):
                self.count += 1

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

        class Orders(LiveView):
            template = """
            <div dj-root><h1>Orders</h1><p id="page">page {{ page }} sort {{ sort }}</p>
              <a id="next" dj-patch="?page=2" href="?page=2">Next</a>
              <select id="sort" dj-patch="?sort={value}"><option value="">-</option><option>name</option></select>
              <a id="plain" href="/orders/?page=5">Five</a> <a id="order" href="/orders/7/">Order 7</a>
              <a id="help" href="/help/">Help</a> <a id="staff" href="/staff/">Staff</a></div>
            """
            page = state("1")
            sort = state("")

            def handle_params(self, params, uri, **kwargs):
                self.page = params.get("page", "1")
                self.sort = params.get("sort", "")

        class Order(LiveView):
            template = """
            <div dj-root><h1>Order {{ pk }}</h1><b id="clicks">{{ clicks }}</b>
              <button id="click" dj-click="click">+</button>
              <button id="back" dj-click="back">Back</button></div>
            """
            pk = state(0)
            clicks = state(0)

            def mount(self, request, pk: int = 0, **kwargs):
                self.pk = pk

            @event_handler()
            def click(self):
                self.clicks += 1

            @event_handler()
            def back(self):
                self.live_redirect("/orders/?page=3")

        class Files(UploadMixin, LiveView):
            template = """
            <div dj-root><h1>Files</h1>
              <input id="file" type="file" dj-upload="photos">
              <div dj-upload-preview="photos"></div><div dj-upload-progress="photos"></div>
              <ul>{% for name in names %}<li>{{ name }}</li>{% endfor %}</ul></div>
            """
            names = state(default_factory=list)

            def mount(self, request, **kwargs):
                self.allow_upload("photos", accept=".png", max_file_size=20_000_000)

            def handle_upload_finished(self, name, entry):
                for done in self.consume_uploaded_entries(name):
                    with done.file as content:
                        digest = hashlib.sha256(content.read()).hexdigest()
                    self.names = [*self.names, "%s %s" % (done.safe_client_name, digest)]

        class Staff(LiveView):
            login_required = True
            template = "<div dj-root><h1>Staff</h1></div>"

        class Clock(LiveView):
            template = """
            <div dj-root><b id="ticks">{{ ticks }}</b><i id="clicks">{{ clicks }}</i>
              <button id="click" dj-click="click">+</button></div>
            """
            tick_every = 0.5
            ticks = state(0)
            clicks = state(0)

            def handle_tick(self):
                # Quiet between bursts, so that calls do wait.
                if time.time() % 4 < 1:
                    self.ticks += 1

            @event_handler()
            def click(self):
                self.clicks += 1

            @event_handler()
            def set_clicks(self, to: int, why: str = ""):
                """Set the number of clicks."""
                self.clicks = to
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

        add_live_view(server, "mcpapp.views.Clock", name="show_clock", description="Show a clock.")

        add_live_view(server, "mcpapp.views.Orders", name="show_orders", description="Show orders.",
                      url="/orders/", views=["mcpapp.views.Order", "mcpapp.views.Staff"])

        add_live_view(server, "mcpapp.views.Files", name="show_files", description="Show files.")
        add_live_view(server, "mcpapp.views.Clock", name="show_ask", description="Show a clock.",
                      actions=["set_clicks"])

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
let queue = Promise.resolve();
async function rpc(method, params) {
  if (!window.oneAtATime) return send(method, params);
  const result = queue.then(() => send(method, params));
  queue = result.catch(() => {});
  return result;
}
async function send(method, params) {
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
  window.seen = {links: [], sizes: [], calls: []};
  const tools = (await rpc('tools/list', {})).tools;
  const uri = tools.find(t => t.name === tool)._meta.ui.resourceUri;
  const page = (await rpc('resources/read', {uri})).contents[0];
  const frame = document.createElement('iframe');
  frame.style.cssText = 'width:600px;height:400px';
  const post = message => frame.contentWindow.postMessage({jsonrpc: '2.0', ...message}, '*');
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
        hostCapabilities: {serverTools: {}, openLinks: {}, updateModelContext: {}},
        hostContext: {theme: 'dark', styles: {variables: {'--color-text-primary': 'red'}}}}});
    } else if (method === 'ui/notifications/initialized') {
      post({method: 'ui/notifications/tool-input', params: {arguments: args}});
      window.toolResult = await rpc('tools/call', {name: tool, arguments: args});
      post({method: 'ui/notifications/tool-result', params: window.toolResult});
    } else if (method === 'tools/call') {
      seen.calls.push(params);
      const target = tools.find(t => t.name === params.name);
      if (!(target._meta.ui.visibility || ['app']).includes('app')) throw new Error('not callable by the app');
      try { post({id, result: await rpc(method, params)}); }
      catch (error) { post({id, error: {code: -32000, message: error.message}}); }
    } else if (method === 'ui/update-model-context') {
      window.context = params.content[0].text;
      post({id, result: {}});
    } else if (method === 'ui/open-link') {
      seen.links.push(params.url);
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

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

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


class Balancer(BaseHTTPRequestHandler):
    """Gives each request to the next server that is up, whoever sent it."""

    ports = []

    def _forward(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or None
        kept = {k: self.headers[k] for k in ("Content-Type", "Accept") if self.headers[k]}
        self.ports.append(self.ports.pop(0))
        url = "http://127.0.0.1:%d%s" % (self.ports[0], self.path)
        try:
            reply = urllib.request.urlopen(urllib.request.Request(url, body, kept), timeout=60)
        except urllib.error.HTTPError as error:
            reply = error
        data = reply.read()
        self.send_response(reply.status)
        self.send_header("Content-Type", reply.headers.get("Content-Type", "text/plain"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _forward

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

    count = int(os.environ.get("MCP_APP_SERVERS", "1"))
    redis = os.environ.get("MCP_APP_REDIS")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]),
    }
    python = os.path.abspath(os.environ.get("DJUST_SERVER_PYTHON", sys.executable))
    servers = {}

    def start():
        port = free_port()
        servers[port] = subprocess.Popen([python, "serve.py", str(port)], cwd=root, env=env)
        for _ in range(150):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/host.html", timeout=1)
                return port
            except OSError:
                time.sleep(0.2)
        raise SystemExit("the server did not start")

    sandbox = ThreadingHTTPServer(("127.0.0.1", 0), Sandbox)
    threading.Thread(target=sandbox.serve_forever, daemon=True).start()
    try:
        ports = [start() for _ in range(count)]
        base = f"http://127.0.0.1:{ports[0]}"
        if count > 1:
            Balancer.ports = ports
            balancer = ThreadingHTTPServer(("127.0.0.1", 0), Balancer)
            threading.Thread(target=balancer.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{balancer.server_port}"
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
            if count == 1 or redis:
                app.locator("#work").click()
                expect("the loading state shows", "#status", "working")
                expect("background work arrives", "#status", "finished")
            shot("mcp-app")

            inner = page.frames[-1]
            widths = "() => ['logo', 'late'].map(id => document.getElementById(id).naturalWidth)"
            check("static images show", inner.evaluate(widths) == [24, 24], inner.evaluate(widths))
            fetched = page.evaluate("() => seen.calls.filter(c => c.arguments.assets).length")
            check("each file is fetched once", fetched == 1, fetched)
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
            check("no console error or policy violation", not console, console)
            allowed = (base, f"http://127.0.0.1:{sandbox.server_port}/", "data:", "about:")
            strays = [r for r in requests if not r[1].startswith(allowed) or r[0] == "about:srcdoc"]
            check("the page makes no request", not strays, strays)
            idle = len(seen["calls"])
            page.wait_for_timeout(1500)
            check("an idle page does not poll", page.evaluate("() => seen.calls.length") == idle)

            page.evaluate("() => { window.loseNextCall = true; }")
            app.locator("#add").click()
            expect("a lost call reconnects and mounts again", "#count", "0", timeout=15000)
            app.locator("#add").click()
            expect("the new connection works", "#count", "1")

            if count > 1:
                for port in ports[1:]:  # whichever held the view, one round loses it
                    servers[port].kill()
                    servers[port].wait()
                    ports.remove(port)
                app.locator("#add").click()
                expect("the view outlives a killed process", "#count", "2")
                ports.append(start())
                gone = ports.pop(0)
                servers[gone].kill()
                servers[gone].wait()
                app.locator("#add").click()
                expect("and the other one", "#count", "3")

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
                after[len(before) :] == ["1" if count == 1 else "3"],
                json.dumps([before, after]),
            )

            page = browser.new_page()
            page.set_default_timeout(5000)
            page.on("pageerror", lambda e: console.append(str(e)))
            page.goto(base + "/host.html")
            console.clear()
            page.evaluate(
                "url => startHost(url, 'show_orders', {})",
                f"http://127.0.0.1:{sandbox.server_port}/",
            )
            app = page.frame_locator("iframe").frame_locator("iframe")
            expect("a view with links mounts", "#page", "page 1")
            app.locator("#next").click()
            expect("dj-patch changes the view's URL", "#page", "page 2")
            app.locator("#sort").select_option("name")
            expect("a field with dj-patch too", "#page", "page 2 sort name")
            app.locator("#plain").click()
            expect("and a plain link to the same view", "#page", "page 5 sort")
            app.locator("#order").click()
            expect("a link moves to a listed view", "h1", "Order 7")
            app.locator("#click").click()
            expect("which works", "#clicks", "1")
            app.locator("#back").click()
            expect("live_redirect moves back", "#page", "page 3")
            app.locator("#help").click()
            page.wait_for_timeout(500)
            links = page.evaluate("() => seen.links")
            check("another page opens outside", links == ["https://shop.example/help/"], links)
            app.locator("#staff").click()
            expect("a view that refuses gives the first one back", "#page", "page 1")
            links = page.evaluate("() => seen.links")[1:]
            login = "https://shop.example/accounts/login/"
            check("its login opens outside", links == [login], links)
            check("navigation causes no error", not console, console)

            if count == 1 or redis:  # an upload stays with the process that began it
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.on("pageerror", lambda e: console.append(str(e)))
                page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
                page.goto(base + "/host.html")
                console.clear()
                page.evaluate(
                    "url => startHost(url, 'show_files', {})",
                    f"http://127.0.0.1:{sandbox.server_port}/",
                )
                app = page.frame_locator("iframe").frame_locator("iframe")
                app.locator("#file").wait_for()
                data = PNG + os.urandom(5_000_000)
                start = time.time()
                app.locator("#file").set_input_files(
                    {"name": "big.png", "mimeType": "image/png", "buffer": data}
                )
                digest = hashlib.sha256(data).hexdigest()
                expect("a file arrives whole", "li", "big.png " + digest, timeout=30000)
                calls = page.evaluate("() => seen.calls.map(c => JSON.stringify(c).length)")
                print("     5 MB in %.1f s, %d calls" % (time.time() - start, len(calls)))
                check("no call is larger than 1 MB", max(calls) < 1_000_000, max(calls))
                shown = page.frames[-1].evaluate(
                    "() => [...document.querySelectorAll('[dj-upload-preview] img')]"
                    ".map(i => i.src.slice(0, 5))"
                )
                check("the preview shows", shown == ["data:"], shown)
                check("uploads cause no policy violation", not console, console)
                app.locator("#file").set_input_files(
                    {"name": "bad.exe", "mimeType": "image/png", "buffer": b"MZ"}
                )
                page.wait_for_timeout(500)
                check("a refused file does not arrive", app.locator("li").count() == 1)
                app.locator("#file").set_input_files(
                    {"name": "small.png", "mimeType": "image/png", "buffer": PNG}
                )
                expect("the next one does", "li", "small.png")

            # What the model asks for, in both kinds of host.
            for label, queued in (("", False), (" (host queues calls)", True)):
                page = browser.new_page()
                page.set_default_timeout(8000)
                page.on("pageerror", lambda e: console.append(str(e)))
                page.goto(base + "/host.html")
                page.evaluate(
                    "([url, queued]) => { window.oneAtATime = queued;"
                    " return startHost(url, 'show_ask', {}); }",
                    [f"http://127.0.0.1:{sandbox.server_port}/", queued],
                )
                app = page.frame_locator("iframe").frame_locator("iframe")
                app.locator("#click").click()
                expect("the page works" + label, "#clicks", "1")
                page.wait_for_timeout(2500)

                def act(to, why="<b>because</b>"):
                    page.evaluate(
                        """([to, why]) => {
                          const view_id = toolResult.content[0].text.split('\\n')[0].slice(9);
                          window.answer = null;
                          rpc('tools/call', {name: 'show_ask_set_clicks', arguments: {
                            view_id, to, why}}).then(r => { window.answer = r.content[0].text; });
                        }""",
                        [to, why],
                    )
                    app.locator("dialog").wait_for()

                def answered():
                    page.wait_for_function("() => window.answer", timeout=10000)
                    return page.evaluate("() => window.answer")

                act(40)
                asked = app.locator("dialog").inner_text()
                check("the request is shown whole" + label, "<b>because</b>" in asked, asked)
                focus = page.frames[-1].evaluate("() => document.activeElement.textContent")
                check("the safe answer has the focus" + label, focus == "Decline", focus)
                shot("mcp-app-request" + ("-queued" if queued else ""))
                check("nothing ran yet" + label, app.locator("#clicks").inner_text() == "1")
                page.wait_for_timeout(800)
                app.get_by_role("button", name="Approve").click()
                expect("an approved action runs" + label, "#clicks", "40")
                text = answered()
                if queued:
                    check("the model is not kept waiting", "not answered yet" in text, text)
                    page.wait_for_function("() => window.context")
                    text = page.evaluate("() => window.context")
                check("the model learns it" + label, "it was done" in text and "40" in text, text)
                app.locator("#click").click()
                expect("the page goes on" + label, "#clicks", "41")
                act(50, "\n".join(["line"] * 60) + "\nthe end")
                page.wait_for_timeout(800)
                approve = app.get_by_role("button", name="Approve")
                approve.scroll_into_view_if_needed()
                end = app.locator("dd").last.bounding_box()
                below = approve.bounding_box()["y"] >= end["y"] + end["height"]
                check(
                    "a long request pushes the buttons down" + label, below and end["height"] > 800
                )
                app.get_by_role("button", name="Decline").click()
                page.wait_for_timeout(500)
                check(
                    "a declined one does not run" + label,
                    app.locator("#clicks").inner_text() == "41",
                )
                if not queued:
                    check("the model learns that too", "declined" in answered())

            # Updates nobody clicked for, in a host that runs calls side by side
            # and in one that runs them one at a time.
            for label, queued in (("", False), (" (host queues calls)", True)):
                page = browser.new_page()
                page.goto(base + "/host.html")
                page.evaluate(
                    "([url, queued]) => { window.oneAtATime = queued;"
                    " return startHost(url, 'show_clock', {}); }",
                    [f"http://127.0.0.1:{sandbox.server_port}/", queued],
                )
                app = page.frame_locator("iframe").frame_locator("iframe")
                app.locator("#ticks").wait_for(timeout=1500)
                clicks = []
                deadline = time.time() + 6
                while time.time() < deadline:
                    start = time.time()
                    app.locator("#click").click()
                    done = app.locator("#clicks").get_by_text(str(len(clicks) + 1), exact=True)
                    done.wait_for(timeout=8000)
                    clicks.append(time.time() - start)
                    page.wait_for_timeout(700)
                app.locator("#ticks").get_by_text(re.compile("[2-9]")).wait_for(timeout=5000)
                ticks = int(app.locator("#ticks").inner_text())
                calls = page.evaluate("() => seen.calls")
                waits = sum(1 for call in calls if call["arguments"].get("wait"))
                print(
                    "     %d ticks, %d calls, %d of them open; click to patch: worst %.0f ms, last %.0f ms"
                    % (ticks, len(calls), waits, max(clicks) * 1000, clicks[-1] * 1000)
                )
                check("updates arrive by themselves" + label, ticks >= 2, ticks)
                check("a click is quick while a call is open" + label, clicks[-1] < 0.6, clicks)
                if not queued:
                    check("no click ever waited", max(clicks) < 0.6, clicks)
            browser.close()
    finally:
        for server in servers.values():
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
