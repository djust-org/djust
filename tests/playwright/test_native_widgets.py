"""Drive the standalone manifest-backed widget demo in Chromium."""

import json
import os
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Browser, Page, Request, WebSocket, expect, sync_playwright

from ._transports import INIT, TransportWatch

NOTES_ASSET = re.compile(r"/djust/widgets/notes(?:\.[^/]+)?\.js$")
HASHED_NOTES_ASSET = re.compile(r"/djust/widgets/notes\.[0-9a-f]{12}\.js$")


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("DJUST_BROWSER_CHANNEL"))
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = browser.new_context()
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(
        """window.cspViolations = [];
        document.addEventListener('securitypolicyviolation', event => {
            window.cspViolations.push(`${event.violatedDirective}: ${event.blockedURI}`);
        });"""
    )
    try:
        yield page
        assert errors == []
        assert page.evaluate("window.cspViolations") == []
    finally:
        context.close()


def _notes_requests(page: Page) -> list[str]:
    urls: list[str] = []

    def record(request: Request) -> None:
        if NOTES_ASSET.search(urlsplit(request.url).path):
            urls.append(request.url)

    page.on("request", record)
    return urls


def _open_view(page: Page, path: str, transport: str, calls: list[str]) -> WebSocket | None:
    base = os.getenv("DJUST_BASE_URL", "http://127.0.0.1:64747").rstrip("/")
    sockets: list[WebSocket] = []
    if transport == "websocket":

        def record_frame(raw: str | bytes) -> None:
            frame = json.loads(raw)
            if frame.get("type") == "event":
                calls.append(frame["event"])

        def record_socket(socket: WebSocket) -> None:
            if urlsplit(socket.url).path == "/ws/live/":
                sockets.append(socket)
                socket.on("framesent", record_frame)

        page.on("websocket", record_socket)
    else:

        def record_post(request: Request) -> None:
            event = request.headers.get("x-djust-event")
            if request.method == "POST" and event:
                calls.append(event)

        page.on("request", record_post)
        page.add_init_script(INIT["http"])

    response = page.goto(base + path)
    assert response is not None and response.ok, f"GET {path} returned {response}"
    policy = response.headers["content-security-policy"]
    assert re.search(r"script-src 'nonce-[\w-]+' 'strict-dynamic'", policy)
    assert "'unsafe-inline'" not in policy and "'unsafe-eval'" not in policy
    # In a strict CSP document, pass a function to avoid Playwright's eval of predicates.
    if transport == "websocket":
        page.wait_for_function("() => window.djust?.liveViewInstance?.viewMounted === true")
        assert len(sockets) == 1
        return sockets[0]
    page.wait_for_function("() => window.djust?.liveViewInstance?.httpOnly === true")
    return None


def _assert_transport(watch: TransportWatch, transport: str) -> None:
    failures: list[str] = []
    watch.check(transport, transport, failures)
    assert not failures, "\n".join(failures)


def _assert_single_hashed_asset(urls: list[str]) -> None:
    assert len(urls) == 1, urls
    assert HASHED_NOTES_ASSET.search(urlsplit(urls[0]).path), urls[0]


@pytest.mark.parametrize("transport", ["websocket", "http"])
def test_widget_instances_and_save_actions(page: Page, transport: str) -> None:
    urls = _notes_requests(page)
    calls: list[str] = []
    watch = TransportWatch(page)
    socket = _open_view(page, "/", transport, calls)
    left_editor = page.locator("#left-editor")
    right_editor = page.locator("#right-editor")
    left = left_editor.get_by_role("textbox", name="Left draft", exact=True)
    right = right_editor.get_by_role("textbox", name="Right draft", exact=True)
    expect(left_editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
    expect(right_editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
    _assert_single_hashed_asset(urls)

    left_text = 'Left <draft> "&"'
    left.fill(left_text)
    right.fill("Unsent right draft")
    expect(page.locator("#save-count")).to_have_text("Server saves 0")
    update_props = page.get_by_role("button", name="Update left props", exact=True)
    widget_id = None
    if socket is None:
        with page.expect_response(
            lambda response: response.request.headers.get("x-djust-event") == "bump_left"
        ) as http_response:
            update_props.click()
        assert http_response.value.ok
        frame = http_response.value.json()
    else:

        def is_prop_update(raw: str | bytes) -> bool:
            frame = json.loads(raw)
            return frame.get("type") == "render" and frame.get("event_name") == "bump_left"

        widget_id = left_editor.get_attribute("dj-id")
        assert widget_id is not None
        with socket.expect_event("framereceived", predicate=is_prop_update) as ws_response:
            update_props.click()
        frame = json.loads(ws_response.value)
    assert "html" not in frame, f"The first widget prop update sent full HTML over {transport}"
    prop_patches = [
        patch
        for patch in frame["patches"]
        if patch["type"] == "SetAttr"
        and patch["key"] == "dj-hook-value-props"
        and (widget_id is None or patch.get("d") == widget_id)
    ]
    assert [json.loads(patch["value"]) for patch in prop_patches] == [
        {"label": "Left", "revision": 1}
    ]
    expect(left_editor.get_by_text("Server revision 1", exact=True)).to_be_visible()
    expect(right_editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
    expect(left).to_have_value(left_text)
    expect(right).to_have_value("Unsent right draft")

    if socket is not None:
        received: list[str] = []
        socket.on("framereceived", lambda raw: received.append(json.loads(raw)["type"]))
        left_editor.evaluate("node => node.setAttribute('data-recovery-probe', 'pending')")
        page.evaluate("() => window.djust.liveViewInstance.sendMessage({type: 'request_html'})")
        expect(left_editor).not_to_have_attribute("data-recovery-probe", "pending")
        assert "html_recovery" in received
        expect(left_editor.get_by_text("Server revision 1", exact=True)).to_be_visible()
        expect(right_editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
        expect(left).to_have_value(left_text)
        expect(right).to_have_value("Unsent right draft")

    left_editor.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#left-saved")).to_have_text(left_text)
    expect(page.locator("#right-saved")).to_be_empty()
    expect(page.locator("#save-count")).to_have_text("Server saves 1")

    page.get_by_role("button", name="Remove right editor", exact=True).click()
    expect(right_editor).to_have_count(0)
    expect(left).to_have_value(left_text)
    page.get_by_role("button", name="Restore right editor", exact=True).click()
    expect(right).to_have_value("")
    expect(right_editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
    expect(left).to_have_value(left_text)

    right.fill("Restored right draft")
    right_editor.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#right-saved")).to_have_text("Restored right draft")
    expect(page.locator("#left-saved")).to_have_text(left_text)
    expect(page.locator("#save-count")).to_have_text("Server saves 2")
    assert calls == ["bump_left", "save_left", "toggle_right", "toggle_right", "save_right"]
    _assert_single_hashed_asset(urls)
    _assert_transport(watch, transport)


@pytest.mark.parametrize("transport", ["websocket", "http"])
def test_ticket_routing_preserves_an_unsaved_handoff(page: Page, transport: str) -> None:
    calls: list[str] = []
    watch = TransportWatch(page)
    _open_view(page, "/tutorial/", transport, calls)
    ticket_team = page.locator("#ticket-team")
    editor = page.locator("#handoff-editor")
    draft = editor.get_by_role("textbox", name="Support handoff draft", exact=True)
    expect(ticket_team).to_have_text("Support")
    expect(editor.get_by_text("Server revision", exact=False)).to_have_count(0)
    note = "Refund requested Friday. Please check the payment status."
    draft.fill(note)
    expect(page.locator("#saved-handoff")).to_have_text("No handoff recorded yet.")

    page.get_by_role("button", name="Route to Billing", exact=True).click()
    expect(ticket_team).to_have_text("Billing")
    expect(editor.get_by_role("textbox", name="Billing handoff draft", exact=True)).to_have_value(
        note
    )
    editor.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#saved-handoff")).to_have_text(note)
    page.get_by_role("button", name="Route to Support", exact=True).click()
    expect(ticket_team).to_have_text("Support")
    expect(draft).to_have_value(note)
    assert calls == ["reroute_ticket", "save_handoff", "reroute_ticket"]
    _assert_transport(watch, transport)


def test_bare_liveview_does_not_request_widget_asset(page: Page) -> None:
    urls = _notes_requests(page)
    calls: list[str] = []
    watch = TransportWatch(page)
    _open_view(page, "/bare/", "websocket", calls)
    expect(page.get_by_role("heading", name="Bare LiveView")).to_be_visible()
    page.get_by_role("button", name="Increment counter").click()
    expect(page.get_by_text("Counter 1", exact=True)).to_be_visible()
    assert calls == ["increment"]
    assert urls == []
    _assert_transport(watch, "websocket")


def test_unavailable_asset_leaves_liveview_usable(page: Page) -> None:
    requests = _notes_requests(page)
    page.route(
        re.compile(r"/djust/widgets/notes\.[0-9a-f]{12}\.js(?:\?|$)"), lambda route: route.abort()
    )
    calls: list[str] = []
    _open_view(page, "/", "websocket", calls)
    fallback = page.get_by_text("This widget is unavailable.", exact=True)
    expect(fallback).to_have_count(2)
    page.get_by_role("button", name="Update left props", exact=True).click()
    expect(page.locator("#left-editor")).to_have_attribute(
        "dj-hook-value-props", re.compile(r'"revision":1')
    )
    expect(fallback).to_have_count(2)
    assert calls == ["bump_left"]
    assert len(requests) == 1


@pytest.mark.parametrize("transport", ["websocket", "http"])
def test_first_widget_insert_loads_hashed_asset(page: Page, transport: str) -> None:
    urls = _notes_requests(page)
    calls: list[str] = []
    watch = TransportWatch(page)
    _open_view(page, "/late/", transport, calls)
    editor = page.locator("#left-editor")
    expect(editor).to_have_count(0)
    expect(page.locator("#right-editor")).to_have_count(0)
    assert urls == []

    with page.expect_response(
        lambda response: bool(NOTES_ASSET.search(urlsplit(response.url).path))
    ) as info:
        page.get_by_role("button", name="Show left editor", exact=True).click()
    assert info.value.ok
    _assert_single_hashed_asset(urls)
    expect(editor.get_by_text("Server revision 0", exact=True)).to_be_visible()
    editor.get_by_role("textbox", name="Left draft", exact=True).fill("Late draft")
    editor.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#left-saved")).to_have_text("Late draft")
    expect(page.locator("#save-count")).to_have_text("Server saves 1")
    assert calls == ["show_left", "save_left"]
    _assert_transport(watch, transport)
