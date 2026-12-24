"""The generated service workers show nobody another visitor's page or data.

Each script runs in Node with a stub of the worker globals: one cache, one
network. What a request is answered with, and what is stored, is asserted.
"""

import json
import shutil
import subprocess

import pytest

HARNESS = """
const fs = require('fs');
const vm = require('vm');
const [script, plan] = process.argv.slice(2).map(name => fs.readFileSync(name, 'utf8'));
const { stored, network, requests, install } = JSON.parse(plan);
const ORIGIN = 'https://site.example';
const caches_ = new Map();
const key = request => new URL(typeof request === 'string' ? request : request.url, ORIGIN).href;
const cache = name => {
    if (!caches_.has(name)) caches_.set(name, new Map());
    const entries = caches_.get(name);
    return {
        match: async request => entries.get(key(request))?.clone(),
        put: async (request, response) => { entries.set(key(request), response); },
        delete: async request => entries.delete(key(request)),
        keys: async () => [...entries.keys()].map(url => ({ url })),
        addAll: async urls => { for (const url of urls) entries.set(key(url), await fetch(url)); },
    };
};
const caches = {
    open: async name => cache(name),
    match: async request => {
        for (const name of caches_.keys()) {
            const found = await cache(name).match(request);
            if (found) return found;
        }
    },
    keys: async () => [...caches_.keys()],
    delete: async name => caches_.delete(name),
};
const answer = spec => new Response(spec.body, { status: 200, headers: spec.headers || {} });
const fetched = [];
const fetch = async (request, options = {}) => {
    const path = new URL(key(request)).pathname;
    fetched.push(path);
    if (!network[path]) throw new TypeError('offline');
    const { anonymous, ...spec } = network[path];
    const visitor = anonymous && options.credentials === 'omit';
    const response = answer(visitor ? anonymous : spec);
    if (visitor && anonymous.redirected) {
        Object.defineProperty(response, 'redirected', { value: true });
    }
    Object.defineProperty(response, 'type', { value: 'basic' });
    return response;
};
const listeners = {};
const self = {
    location: new URL(ORIGIN + '/sw.js'),
    addEventListener: (type, listener) => (listeners[type] ||= []).push(listener),
    skipWaiting: () => {}, clients: { claim: async () => {}, matchAll: async () => [] },
    registration: {},
};
self.self = self;
const context = vm.createContext({
    self, caches, fetch, URL, Response, Headers, Request, console, setTimeout, clearTimeout, Date,
    indexedDB: {},
});
vm.runInContext(script, context);
(async () => {
    const names = [vm.runInContext("typeof CACHE_NAME === 'string' ? CACHE_NAME : ''", context)];
    for (const [name, path, spec] of stored) {
        await cache(name || names[0]).put(ORIGIN + path, answer(spec));
    }
    for (const type of install ? ['install', 'activate'] : []) {
        const waits = [];
        for (const listener of listeners[type] || []) listener({ waitUntil: p => waits.push(p) });
        await Promise.all(waits);
    }
    const answers = [];
    for (const { path, mode, destination, accept, method } of requests) {
        const request = {
            url: ORIGIN + path, method: method || 'GET', mode: mode || 'cors',
            destination: destination || '', headers: new Headers({ Accept: accept || '*/*' }),
            clone() { return this; },
        };
        let reply = null;
        const waits = [];
        const event = {
            request, respondWith: promise => { reply ??= promise; }, waitUntil: p => waits.push(p),
        };
        for (const listener of listeners.fetch || []) listener(event);
        const response = reply && await reply;
        answers.push(response ? await response.text() : null);
        await Promise.allSettled(waits);
        await new Promise(done => setTimeout(done, 5));
    }
    const kept = [];
    for (const [name, entries] of caches_) for (const url of entries.keys()) kept.push(new URL(url).pathname);
    process.stdout.write(JSON.stringify({ answers, kept, fetched }));
})();
"""


def _run(tmp_path, script, *, stored=(), network=None, requests=(), install=False):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    files = {
        "harness.js": HARNESS,
        "sw.js": script,
        "plan.json": json.dumps(
            {
                "stored": list(stored),
                "network": network or {},
                "requests": list(requests),
                "install": install,
            }
        ),
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    result = subprocess.run(
        [node, *(str(tmp_path / name) for name in files)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _pwa(strategy, precache_urls=("/static/app.css",)):
    from djust.pwa.service_worker import ServiceWorkerGenerator

    return ServiceWorkerGenerator(
        config={
            "cache_name": "site",
            "cache_strategy": strategy,
            "cache_duration": 86400,
            "offline_page": "/offline/",
            "sync_endpoint": "/api/sync/",
            "precache_urls": list(precache_urls),
            "exclude_patterns": ["/admin/"],
            "enable_background_sync": False,
            "enable_push_notifications": False,
            "version": "1.0.0",
        }
    ).generate_service_worker()


def _command(tmp_path):
    from django.core.management import call_command

    call_command("generate_sw", output=str(tmp_path / "out.js"), stdout=open("/dev/null", "w"))
    return (tmp_path / "out.js").read_text()


PAGE = {"path": "/account/", "mode": "navigate", "destination": "document"}
PRIVATE = {"body": "alice", "headers": {"Vary": "Cookie"}}
STRATEGIES = ["cache_first", "network_first", "stale_while_revalidate"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_page_of_the_session_is_not_stored(tmp_path, strategy):
    done = _run(
        tmp_path,
        _pwa(strategy),
        network={"/account/": PRIVATE, "/api/me/": PRIVATE},
        requests=[PAGE, {"path": "/api/me/"}],
    )
    assert done["answers"][0] in ("alice", None)
    assert not {"/account/", "/api/me/"} & set(done["kept"])


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_page_is_precached_as_a_visitor_sees_it(tmp_path, strategy):
    """The install fetched the listed pages with the session of whoever was logged in."""
    done = _run(
        tmp_path,
        _pwa(strategy, ["/offline/", "/account/", "/missing/"]),
        network={
            "/offline/": {**PRIVATE, "anonymous": {**PRIVATE, "body": "You are offline"}},
            "/account/": {**PRIVATE, "anonymous": {"body": "log in", "redirected": True}},
        },
        stored=[[None, "/account/", PRIVATE]],
        requests=[{**PAGE, "path": "/gone/"}],
        install=True,
    )
    assert done["kept"] == ["/offline/"]
    assert done["answers"] == ["You are offline"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_new_worker_drops_the_pages_an_old_one_stored(tmp_path, strategy):
    plan = {
        "stored": [[None, "/account/", PRIVATE], [None, "/static/a.css", {"body": "css"}]],
        "requests": [PAGE],
    }
    # Offline, before the clean-up and after it.
    for install in (False, True):
        done = _run(tmp_path, _pwa(strategy, []), install=install, **plan)
        assert done["answers"][0] != "alice"
    assert done["kept"] == ["/static/a.css"]


def test_a_data_request_is_not_answered_from_the_cache(tmp_path):
    """``cache_first`` kept the first JSON answer for a day."""
    done = _run(
        tmp_path,
        _pwa("cache_first"),
        network={"/api/items/": {"body": "[]"}, "/static/a.js": {"body": "js"}},
        requests=[{"path": "/api/items/"}, {"path": "/static/a.js", "destination": "script"}],
    )
    assert "/api/items/" not in done["kept"]
    assert "/static/a.js" in done["kept"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_an_event_stream_is_left_alone(tmp_path, strategy):
    """The worker waited for the end of a stream that has none."""
    done = _run(
        tmp_path,
        _pwa(strategy),
        network={"/djust/sse/1/": {"body": "x"}},
        requests=[{"path": "/djust/sse/1/", "accept": "text/event-stream"}],
    )
    assert done["answers"] == [None] and done["kept"] == []


@pytest.mark.django_db
def test_generate_sw_loads_pages_from_the_network(tmp_path):
    """A page stored for one user was the answer for the next."""
    stored = [["", "/account/", {"body": "stale"}], ["", "/offline/", {"body": "offline"}]]
    done = _run(
        tmp_path,
        _command(tmp_path),
        stored=stored,
        network={"/account/": PRIVATE},
        requests=[PAGE, {"path": "/other/", "mode": "navigate"}],
    )
    assert done["answers"][0] == "alice"
    assert done["fetched"][0] == "/account/"
    assert "/other/" not in done["kept"]


@pytest.mark.django_db
def test_generate_sw_drops_prefetched_pages_at_a_login_or_logout(tmp_path):
    fresh = {"body": "prefetched", "headers": {"sw-cached-time": "9999999999999"}}
    done = _run(
        tmp_path,
        _command(tmp_path),
        stored=[["djust-prefetch", "/account/", fresh]],
        network={"/account/": {"body": "network"}, "/logout/": {"body": ""}},
        requests=[{"path": "/logout/", "method": "POST"}, PAGE],
    )
    assert done["answers"][1] == "network"


@pytest.mark.django_db
def test_generate_sw_uses_a_prefetched_page_once(tmp_path):
    fresh = {"body": "prefetched", "headers": {"sw-cached-time": "9999999999999"}}
    done = _run(
        tmp_path,
        _command(tmp_path),
        stored=[["djust-prefetch", "/account/", fresh]],
        network={"/account/": {"body": "network"}},
        requests=[PAGE, PAGE],
    )
    assert done["answers"] == ["prefetched", "network"]
