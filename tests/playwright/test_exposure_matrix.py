#!/usr/bin/env python3
"""ADR-038 E5: explicit exposure in a real browser, over WebSocket and SSE.

Drives ``/demos/exposure/`` (explicit policy) on the demo server through mount, events,
background work, a failing handler under DEBUG, ``url_change``, a socket
reconnect, cross-worker restore (a second server process on the same database)
and live back-navigation. After each flow it asserts at every destination the
browser and the server expose:

- the page HTML;
- every frame the client received (WebSocket frames, or SSE events captured
  by an init script that listens alongside djust's own listeners);
- the server log, when ``E5_SERVER_LOG`` points at it;
- the stored Django session rows, decoded, which are NOT a client destination
  and have their own contract (below).

The explicit view must never leak ``E5_UNDECLARED_SENTINEL`` (an ordinary
attribute) or ``E5_PRIVATE_SENTINEL`` (an underscore attribute) to any
client-facing destination (page, frames, patches, tokens, errors, logs), in
either mode.

The stored session (ADR-038 amendment,
``docs/adr/notes/038-amendment-automatic-server-state.md``; #4107): a view's
state is saved server-side in the caller's own session, so those two values MAY
be in the view's saved-state envelope there and nowhere else in the session;
``E5_FLOOR_SENTINEL`` (held as ``self.password``, a name on the sensitive-field
list) must be in no session under either policy and transport, and at no
destination of the explicit view. The rule is ``_exposure_session_contract.stored_session_failures``. ``E5_ERROR_SENTINEL`` (a handler failure) follows Django (ADR-038 D-a):
under DEBUG the explicit view's error frame must carry it, in production it
must reach no frame, page or log. Run the server with ``DJUST_DEMO_DEBUG=0``
and this script with ``E5_DEBUG=0`` for the production contract. Under DEBUG
the explicit view's own error frame is the control: it must carry the error
sentinel, which proves the frame capture sees what reaches the client. In
either mode, with ``E5_SERVER_LOG`` set, the failing handler's
``E5_LOG_CONTROL`` line must be in the server log, which proves the log checks
read a log this flow wrote to. (The
legacy twin that used to be the control in both modes went with the legacy
policy in 2.0, #4187.)

Over real SSE (the transport is pinned and checked, #3097), an explicit view's
``start_async`` result used to fail: the background task inherited the event
POST's asgiref executors, which die with the POST, so its save answered "State
unavailable. Please reload the page." The #3200 fix detaches such tasks from
the finished request, and every run now requires count=12.

Standalone, like the other scripts here: exits 0 on success and non-zero with
the list of failures. Environment:

- ``E5_BASE`` (default ``http://localhost:8002``): the demo server.
- ``E5_SECOND`` (default ``http://localhost:8003``): a second process on the
  same database and SECRET_KEY, for cross-worker restore. Reported as not run
  when unreachable.
- ``E5_SERVER_LOG``: the demo server's log file, checked for sentinels. Start
  the server with ``DJUST_DEMO_LOG_CONSOLE=1`` so djust's logs reach it.
- ``E5_DEMO_DIR`` (default ``examples/demo_project``): used to decode the
  session store through Django.
"""

import asyncio
import json
import os
import sys
import urllib.request

from playwright.async_api import async_playwright

from _exposure_session_contract import FLOOR_SENTINEL, stored_session_failures
from _transports import INIT, TransportWatch
from djust._internal.transport.protocol import PROTOCOL_VERSION

BASE = os.environ.get("E5_BASE", "http://localhost:8002")
SECOND = os.environ.get("E5_SECOND", "http://localhost:8003")
SERVER_LOG = os.environ.get("E5_SERVER_LOG")
DEMO_DIR = os.environ.get("E5_DEMO_DIR", "examples/demo_project")

# Never reach any destination, in either mode.
SENTINELS = ("E5_UNDECLARED_SENTINEL", "E5_PRIVATE_SENTINEL")
#: Logged by the failing handler before it raises (djust_demos.views.exposure_demo).
LOG_CONTROL = "E5_LOG_CONTROL"
ERROR_SENTINEL = "E5_ERROR_SENTINEL"
# The server's mode (E5_DEBUG=0 when it runs with DJUST_DEMO_DEBUG=0). Errors
# follow Django (ADR-038 D-a): detail under DEBUG, value-free in production.
DEBUG = os.environ.get("E5_DEBUG", "1") != "0"

# Records every SSE event djust listens to, without replacing its listeners.
SSE_CAPTURE = """
(() => {
    window.__e5frames = [];
    const Original = window.EventSource;
    if (!Original) return;
    window.EventSource = function (url, options) {
        const source = new Original(url, options);
        const add = source.addEventListener.bind(source);
        source.addEventListener = function (type, listener, opts) {
            add(type, (event) => window.__e5frames.push(String(event.data)), opts);
            return add(type, listener, opts);
        };
        Object.defineProperty(source, 'onmessage', {
            set(fn) { add('message', (event) => { window.__e5frames.push(String(event.data)); fn(event); }); },
        });
        return source;
    };
    window.EventSource.prototype = Original.prototype;
})();
"""


def reachable(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status < 500
    except Exception:
        return False


def session_dump(session_key):
    """This flow's stored session rows, decoded (values included).

    Only the flow's own session: another flow's rows are not this view's.
    """
    sys.path.insert(0, os.path.abspath(DEMO_DIR))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")
    import django

    django.setup()
    from django.contrib.sessions.models import Session

    rows = Session.objects.filter(session_key=session_key)
    return [row.get_decoded() for row in rows]


async def session_key_of(context):
    for cookie in await context.cookies():
        # Projects rename it (the demo uses djust_demo_sessionid).
        if cookie["name"].endswith("sessionid"):
            return cookie["value"]
    return None


# Mounts the view over a raw WebSocket to another worker. The browser sends
# the session cookie (cookies ignore the port), so this is a reconnect of the
# same session landing on a different process.
CROSS_WORKER_MOUNT = """
async ([wsUrl, view, path, protocol]) => new Promise((resolve) => {
    const socket = new WebSocket(wsUrl);
    const timer = setTimeout(() => { socket.close(); resolve({error: 'timeout'}); }, 8000);
    // A mount frame that does not name the wire protocol is closed with 4409
    // (#3658); report the close code instead of waiting for the timeout.
    socket.onclose = (event) => {
        clearTimeout(timer);
        resolve({error: 'closed ' + event.code + ' ' + (event.reason || '')});
    };
    socket.onmessage = (event) => {
        const frame = JSON.parse(event.data);
        if (frame.type === 'connect') {
            socket.send(JSON.stringify({
                type: 'mount', protocol: protocol, view: view, params: {}, url: path,
            }));
        } else if (frame.type === 'mount' || frame.type === 'error'
                   || (frame.type === 'render' && frame.source === 'mount')) {
            clearTimeout(timer); socket.close(); resolve(frame);
        }
    };
    socket.onerror = () => { clearTimeout(timer); resolve({error: 'socket error'}); };
})
"""


def log_tail(offset):
    if not SERVER_LOG or not os.path.exists(SERVER_LOG):
        return ""
    with open(SERVER_LOG, encoding="utf-8", errors="replace") as handle:
        handle.seek(offset)
        return handle.read()


def log_offset():
    if not SERVER_LOG or not os.path.exists(SERVER_LOG):
        return 0
    return os.path.getsize(SERVER_LOG)


async def text(page, selector):
    return await page.evaluate(
        f"() => (document.querySelector({json.dumps(selector)}) || {{}}).textContent"
    )


async def wait_text(page, selector, expected, timeout=8000):
    await page.wait_for_function(
        """([selector, expected]) => {
            const el = document.querySelector(selector);
            return el && el.textContent.trim() === expected;
        }""",
        arg=[selector, expected],
        timeout=timeout,
    )


async def wait_mounted(page):
    # ``liveViewInstance`` is assigned before the transport even connects, so
    # it is no mount signal: a click sent before the mount frame is applied
    # falls back to an HTTP POST, which slow CI runners hit. ``viewMounted``
    # flips only once the mount frame is applied (and resets on disconnect,
    # so the reconnect check below waits for the remount too).
    await page.wait_for_function(
        "() => !!(window.djust && window.djust.liveViewInstance"
        " && window.djust.liveViewInstance.viewMounted)",
        timeout=10000,
    )


async def run_flow(browser, transport, failures, notes):
    policy = "explicit"
    label = f"{policy}/{transport}"
    path = "/demos/exposure/"
    context = await browser.new_context()
    frames = []
    if transport == "sse":
        # Pin the transport: the page's own configuration script sets
        # DJUST_USE_WEBSOCKET after a plain assignment in an init script, so
        # every "SSE" run used to be a WebSocket run (#3097).
        await context.add_init_script(INIT["sse"] + SSE_CAPTURE)
    page = await context.new_page()
    watch = TransportWatch(page)
    page.on(
        "websocket",
        lambda ws: ws.on(
            "framereceived",
            lambda payload: frames.append(payload if isinstance(payload, str) else str(payload)),
        ),
    )
    start = log_offset()

    async def received():
        if transport == "sse":
            return frames + (await page.evaluate("() => window.__e5frames || []"))
        return frames

    async def error_frames():
        found = []
        for raw in await received():
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if isinstance(frame, dict) and frame.get("type") == "error":
                found.append(frame)
        return found

    async def wait_for_error_frame(before=0, timeout=10.0):
        # Event-driven (#3137 shape): the failing turn's error frame, not a
        # fixed 800 ms that a freshly started server can overrun. ``before``
        # counts error frames already received.
        deadline = asyncio.get_running_loop().time() + timeout
        while len(await error_frames()) <= before:
            if asyncio.get_running_loop().time() >= deadline:
                failures.append(f"{label}: the failing handler sent no error frame")
                return
            await asyncio.sleep(0.1)

    await page.goto(BASE + path, timeout=60000)
    await wait_mounted(page)
    await wait_text(page, "#matrix-count", "0")

    await page.click("#matrix-increment")
    await wait_text(page, "#matrix-count", "1")
    await page.click("#matrix-increment")
    await wait_text(page, "#matrix-count", "2")
    await page.click("#matrix-spawn")
    await wait_text(page, "#matrix-count", "12", timeout=10000)
    await page.click("#matrix-page2")
    await wait_text(page, "#matrix-page", "2")
    errors_before = len(await error_frames())
    await page.click("#matrix-boom")
    await wait_for_error_frame(errors_before)
    # The DEBUG dev overlay opens on the error; dismiss it like a developer.
    await page.evaluate("() => document.getElementById('djust-error-overlay')?.remove()")

    all_frames = "\n".join(await received())
    html = await page.content()
    for sentinel in SENTINELS:
        if sentinel in html:
            failures.append(f"{label}: {sentinel} in page HTML")
        if sentinel in all_frames:
            failures.append(f"{label}: {sentinel} in received frames")
    if DEBUG and ERROR_SENTINEL not in all_frames:
        failures.append(f"{label}: DEBUG error frame lacks the Django-like detail (D-a)")
    if not DEBUG:
        if ERROR_SENTINEL in all_frames:
            failures.append(f"{label}: production error frame carries the exception text")
        if ERROR_SENTINEL in html:
            failures.append(f"{label}: production page HTML carries the exception text")

    if transport == "websocket":
        # Reconnect: declared server state survives, nothing else does.
        await page.evaluate("() => window.djust.liveViewInstance.ws.close()")
        await page.wait_for_timeout(1500)
        await wait_mounted(page)
        try:
            await wait_text(page, "#matrix-count", "12", timeout=10000)
        except Exception:
            failures.append(
                f"{label}: reconnect did not restore count=12 "
                f"(got {await text(page, '#matrix-count')!r})"
            )

        # Cross-worker: a WebSocket mount of the same session on a second
        # process (same database) restores declared state. A full page
        # load mounts fresh by design, so this exercises the reconnect path.
        if reachable(SECOND + path):
            ws_url = SECOND.replace("http", "ws", 1) + "/ws/live/"
            view = "djust_demos.views.exposure_demo.ExposureMatrixView"
            frame = await page.evaluate(CROSS_WORKER_MOUNT, [ws_url, view, path, PROTOCOL_VERSION])
            if (
                frame.get("type") == "mount"
                or (frame.get("type") == "render" and frame.get("source") == "mount")
            ) and ">12<" in (frame.get("html") or ""):
                notes.append(f"{label}: cross-worker WebSocket restore on {SECOND} verified")
            else:
                failures.append(f"{label}: cross-worker restore failed: {json.dumps(frame)[:300]}")
            for sentinel in SENTINELS:
                if sentinel in json.dumps(frame):
                    failures.append(f"{label}: {sentinel} in the cross-worker mount frame")
        else:
            notes.append(f"{label}: cross-worker NOT RUN ({SECOND} unreachable)")

        # Live back-navigation restores the client-persisted page field.
        await page.click("#matrix-away")
        await page.wait_for_timeout(1500)
        await page.go_back()
        await page.wait_for_timeout(1500)
        try:
            await wait_text(page, "#matrix-page", "2", timeout=8000)
            notes.append(f"{label}: back-navigation restored page=2")
        except Exception:
            failures.append(
                f"{label}: back-navigation did not restore page=2 "
                f"(got {await text(page, '#matrix-page')!r})"
            )

        all_frames = "\n".join(await received())
        for sentinel in SENTINELS:
            if sentinel in all_frames:
                failures.append(f"{label}: {sentinel} in frames after reconnect/navigation")

    stored = await asyncio.to_thread(session_dump, await session_key_of(context))
    if not stored:
        failures.append(f"{label}: no stored session found for this flow")
    logged = log_tail(start)
    if SERVER_LOG:
        # Positive control, in both modes: the failing handler logs LOG_CONTROL
        # before it raises, so the checks below read a log this flow wrote to
        # (in production this replaces the legacy twin's control, which logged
        # the error detail).
        if LOG_CONTROL not in logged:
            failures.append(f"{label}: control failed, {LOG_CONTROL} not in the server log")
        for sentinel in SENTINELS:
            if sentinel in logged:
                failures.append(f"{label}: {sentinel} in the server log")
        if not DEBUG and ERROR_SENTINEL in logged:
            failures.append(f"{label}: production log carries the exception text")
    else:
        notes.append(f"{label}: server log NOT CHECKED (E5_SERVER_LOG unset)")

    # The stored session's own contract: the floor value, and the saved-state
    # envelope for the explicit view.
    rows = await asyncio.to_thread(session_dump, await session_key_of(context))
    failures.extend(stored_session_failures(label, policy, rows))
    # The floor value at every client-facing destination and the log.
    seen = "\n".join(await received()) + (await page.content()) + log_tail(start)
    if FLOOR_SENTINEL in seen:
        failures.append(f"{label}: {FLOOR_SENTINEL} in the page, a frame or the server log")

    watch.check(transport, label, failures)
    await context.close()


async def main():
    failures, notes = [], []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        for transport in ("websocket", "sse"):
            try:
                await run_flow(browser, transport, failures, notes)
            except Exception as exc:  # a stuck step is a failure, reported by name
                failures.append(f"explicit/{transport}: flow did not complete: {exc!r}")
        await browser.close()
    for note in notes:
        print("  -", note)
    if failures:
        print("❌ ADR-038 E5 matrix failures:")
        for failure in failures:
            print("  *", failure)
        return 1
    print("✅ ADR-038 E5 matrix passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
