"""Verify the demo's widget ownership over real LiveView transports."""

import json
import os
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from ._transports import INIT


@pytest.mark.parametrize("transport", ["websocket", "http"])
@pytest.mark.parametrize(
    "framework,suffix,bundle",
    [("React", "", "bundle.js"), ("Vue", "vue/", "vue.js"), ("Svelte", "svelte/", "svelte.js")],
    ids=["react", "vue", "svelte"],
)
def test_widget_adapter_spike(transport: str, framework: str, suffix: str, bundle: str) -> None:
    base = os.getenv("DJUST_BASE_URL", "http://127.0.0.1:64746")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("DJUST_BROWSER_CHANNEL"))
        try:
            page = browser.new_page()
            calls = []
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script(
                """window.widgetLifecycle = [];
                document.addEventListener('widget-spike:lifecycle',
                    event => window.widgetLifecycle.push(event.detail));"""
            )
            url = f"{base}/demos/widget-spike/{suffix}"
            if transport == "websocket":
                with page.expect_websocket() as socket_info:
                    page.goto(url)
                socket = socket_info.value

                def frame_sent(raw: str | bytes) -> None:
                    frame = json.loads(raw)
                    if frame.get("type") == "event":
                        calls.append(frame["event"])

                socket.on("framesent", frame_sent)
                page.wait_for_function("window.djust?.liveViewInstance?.viewMounted === true")
            else:
                page.add_init_script(INIT["http"])
                page.on(
                    "request",
                    lambda request: (
                        calls.append(request.headers["x-djust-event"])
                        if request.method == "POST" and "x-djust-event" in request.headers
                        else None
                    ),
                )
                page.goto(url)
                page.wait_for_function("window.djust?.liveViewInstance?.httpOnly === true")

            expect(
                page.get_by_role("heading", name=f"{framework} widget adapter spike")
            ).to_be_visible()
            expect(page.get_by_role("link", name=framework)).to_have_attribute(
                "aria-current", "page"
            )
            # djust's native widget loader fetched the bundle DJUST_WIDGETS names.
            expect(page.locator("script[data-djust-widget-asset]")).to_have_attribute(
                "src", re.compile(rf"/static/demos/widget-spike/{re.escape(bundle)}(\?|$)")
            )

            left = page.get_by_role("textbox", name="Left draft")
            right = page.get_by_role("textbox", name="Right draft")
            if framework == "Vue":
                mount = page.locator("#left-editor-mount")
                expect(mount.locator(":scope > [data-v-app]")).to_be_attached()
                assert mount.get_attribute("data-v-app") is None
            left.fill('Left <draft> "&"')
            right.fill("Right draft")
            assert calls == []
            page.get_by_role("button", name="Update left props").click()
            expect(page.locator("#left-editor strong")).to_have_text("1")
            expect(page.locator("#right-editor strong")).to_have_text("0")
            expect(left).to_have_value('Left <draft> "&"')
            expect(right).to_have_value("Right draft")

            if transport == "websocket":
                # A client-only attribute on the server-owned wrapper disappears
                # after the real recovery frame morphs it. Widget drafts stay.
                page.evaluate(
                    """() => {
                        document.querySelector('#left-editor').setAttribute('data-recovery-probe', 'pending');
                        window.djust.liveViewInstance.sendMessage({type: 'request_html'});
                    }"""
                )
                page.wait_for_function(
                    "!document.querySelector('#left-editor').hasAttribute('data-recovery-probe')"
                )
                expect(page.locator("#left-editor strong")).to_have_text("1")
                expect(left).to_have_value('Left <draft> "&"')
                expect(right).to_have_value("Right draft")

            assert page.evaluate("window.widgetLifecycle") == [
                {"label": "Left", "phase": "mounted"},
                {"label": "Right", "phase": "mounted"},
            ]
            page.get_by_role("button", name="Save Left").click()
            expect(page.locator("#left-saved")).to_have_text('Left <draft> "&"')
            expect(page.locator("#right-saved")).to_have_text("")
            expect(page.locator("#save-count")).to_have_text("Server saves 1")
            assert calls == ["bump_left", "save_left"]

            page.get_by_role("button", name="Remove right editor").click()
            expect(right).to_have_count(0)
            page.wait_for_function(
                "window.widgetLifecycle.filter(e => e.label === 'Right' && e.phase === 'destroyed').length === 1"
            )
            expect(left).to_have_value('Left <draft> "&"')
            page.get_by_role("button", name="Restore right editor").click()
            expect(right).to_have_value("")
            expect(left).to_have_value('Left <draft> "&"')
            assert page.evaluate("window.widgetLifecycle") == [
                {"label": "Left", "phase": "mounted"},
                {"label": "Right", "phase": "mounted"},
                {"label": "Right", "phase": "destroyed"},
                {"label": "Right", "phase": "mounted"},
            ]
            assert calls == ["bump_left", "save_left", "toggle_right", "toggle_right"]
            assert errors == []
        finally:
            browser.close()
