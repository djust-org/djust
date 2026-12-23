"""Optimistic local writes in a real browser: confirmed, refused, failed, lost."""

import os

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from ._transports import INIT, TransportWatch

LIKED = ("aria-pressed", "true")
NOT_LIKED = ("aria-pressed", "false")

# Every value each button showed, in order, from the moment it is clicked.
RECORD = """() => {
    window.__shown = {};
    window.__rollbacks = [];
    document.addEventListener("djust:local-rollback",
        (event) => window.__rollbacks.push([event.target.id, event.detail.reason]));
    for (const button of document.querySelectorAll(".like")) {
        const shown = window.__shown[button.closest("section").id] = [];
        new MutationObserver(() => {
            const value = button.getAttribute("aria-pressed");
            if (shown.at(-1) !== value) shown.push(value);
        }).observe(button, {attributes: true, attributeFilter: ["aria-pressed"]});
    }
}"""


def shown(page: Page, name: str) -> list[str]:
    return page.evaluate("(name) => window.__shown[name]", name)


@pytest.mark.parametrize("transport", ["websocket", "sse", "http"])
def test_optimistic_likes(transport: str) -> None:
    origin = os.getenv("DJUST_BASE_URL", "http://127.0.0.1:8002")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("DJUST_BROWSER_CHANNEL"))
        try:
            page = browser.new_page()
            watch = TransportWatch(page)
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script(INIT[transport])
            page.goto(f"{origin}/demos/optimistic-likes/")
            ready = "httpOnly" if transport == "http" else "viewMounted"
            page.wait_for_function(f"window.djust?.liveViewInstance?.{ready} === true")
            page.evaluate(RECORD)
            idle = "window.djust._getEventSeqState().pendingEventRefs.length === 0"

            page.locator("#ok .like").click()
            page.wait_for_function(idle)
            expect(page.locator("#ok .like")).to_have_attribute(*LIKED)
            expect(page.locator("#ok")).to_have_attribute("data-dj-local", '{"liked":true}')
            # Confirmed without ever showing the old value again.
            assert shown(page, "ok") == ["true"]

            page.locator("#locked .like").click()
            expect(page.locator("#locked .like")).to_have_attribute(*NOT_LIKED)
            page.wait_for_function("window.__shown.locked.length === 2")
            assert shown(page, "locked") == ["true", "false"]
            assert page.evaluate("window.__rollbacks") == []

            page.locator("#broken .like").click()
            page.wait_for_function("window.__shown.broken.length === 2")
            assert shown(page, "broken") == ["true", "false"]
            assert page.evaluate("window.__rollbacks") == [["broken", "error"]]
            expect(page.locator("#ok .like")).to_have_attribute(*LIKED)

            if transport == "http":
                # The DEBUG error overlay covers the page after a failed handler.
                page.keyboard.press("Escape")
                expect(page.locator("#djust-error-overlay")).to_have_count(0)
                page.context.set_offline(True)
                page.locator("#ok .like").click()
                page.wait_for_function("window.__rollbacks.length === 2")
                assert page.evaluate("window.__rollbacks[1]") == ["ok", "disconnected"]
                expect(page.locator("#ok .like")).to_have_attribute(*LIKED)
                page.context.set_offline(False)

            failures: list[str] = []
            watch.check(transport, "optimistic likes", failures)
            assert failures == []
            assert errors == []
        finally:
            browser.close()
