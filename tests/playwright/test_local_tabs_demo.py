"""Browser comparison for the ADR-045 demo."""

import json
import os

from playwright.sync_api import Page, expect, sync_playwright


def expect_selected(page: Page, widget: str, selected: str) -> None:
    for name in ("overview", "details"):
        tab = page.locator(f"#{widget}-{name}-tab")
        active = name == selected
        expect(tab).to_have_attribute("aria-selected", str(active).lower())
        expect(tab).to_have_attribute("tabindex", "0" if active else "-1")
        panel = page.locator(f"#{tab.get_attribute('aria-controls')}")
        if active:
            expect(panel).to_be_visible()
        else:
            expect(panel).to_be_hidden()


def test_local_tabs_demo() -> None:
    origin = os.getenv("DJUST_BASE_URL", "http://127.0.0.1:8002")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("DJUST_BROWSER_CHANNEL"))
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 800})
            outbound_events: list[str] = []
            posts: list[str] = []
            errors: list[str] = []
            page.on(
                "request",
                lambda request: posts.append(request.url) if request.method == "POST" else None,
            )
            page.on("pageerror", lambda error: errors.append(str(error)))
            with page.expect_websocket() as socket_info:
                page.goto(f"{origin}/demos/local-tabs/")
            socket = socket_info.value

            def record_event(raw: str | bytes) -> None:
                frame = json.loads(raw)
                if frame.get("type") == "event":
                    outbound_events.append(frame["event"])

            socket.on("framesent", record_event)
            page.wait_for_function("window.djust?.liveViewInstance?.viewMounted === true")

            for widget in ("commands", "bindings"):
                expect_selected(page, widget, "overview")
                page.locator(f"#{widget}-details-tab").click()
                expect_selected(page, widget, "details")
                note = page.locator(f"#{widget} textarea")
                note.fill(f"{widget} draft")
                page.locator(f"#{widget}-details-tab").press("ArrowLeft")
                expect(page.locator(f"#{widget}-overview-tab")).to_be_focused()
                expect_selected(page, widget, "overview")
                page.locator(f"#{widget}-overview-tab").press("End")
                expect(page.locator(f"#{widget}-details-tab")).to_be_focused()
                expect_selected(page, widget, "details")
                expect(note).to_have_value(f"{widget} draft")

            page.evaluate(
                """() => {
                    const marker = document.createElement("span");
                    marker.id = "invalid-local-binding";
                    marker.setAttribute("data-dj-local-bind", JSON.stringify({
                        style: ["eq", "active_tab", "overview"],
                        "aria-expanded": "unknown_key"
                    }));
                    document.querySelector("#bindings").append(marker);
                }"""
            )
            page.locator("#bindings-overview-tab").click()
            expect_selected(page, "bindings", "overview")
            assert page.locator("#invalid-local-binding").get_attribute("style") is None
            assert page.locator("#invalid-local-binding").get_attribute("aria-expanded") is None
            page.locator("#invalid-local-binding").evaluate("(element) => element.remove()")
            page.locator("#bindings-details-tab").click()
            expect_selected(page, "bindings", "details")

            assert outbound_events == []
            assert posts == []
            expect(page.locator("#tabs-revision")).to_have_text("Server revision 0")

            page.get_by_role("button", name="Patch both tab sets").click()
            expect(page.locator("#tabs-revision")).to_have_text("Server revision 1")
            assert outbound_events == ["patch_tabs"]
            for widget in ("commands", "bindings"):
                expect_selected(page, widget, "details")
                expect(page.locator(f"#{widget} textarea")).to_have_value(f"{widget} draft")

            page.get_by_role("button", name="Replace panels").click()
            expect(page.locator("#tabs-revision")).to_have_text("Server revision 2")
            expect_selected(page, "bindings", "details")
            expect(
                page.locator("#bindings").get_by_role("heading", name="Details panel")
            ).to_be_visible()
            expect(page.locator("#bindings textarea")).to_have_value("")
            expect(page.locator("#commands-details-tab")).to_have_attribute("aria-selected", "true")
            expect(page.locator("#commands-details-panel-1")).to_be_hidden()
            expect(
                page.locator("#commands").get_by_role("heading", name="Overview panel")
            ).to_be_visible()
            if screenshot := os.getenv("DJUST_TABS_SCREENSHOT"):
                page.screenshot(path=screenshot, full_page=True)
            page.locator("#commands-details-tab").click()
            expect_selected(page, "commands", "details")
            expect(page.locator("#commands textarea")).to_have_value("")

            assert outbound_events == ["patch_tabs", "replace_panels"]
            assert posts == []
            assert errors == []
        finally:
            browser.close()
