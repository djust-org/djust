"""Two browsers on /demos/live-query/: a write from one shows in the other."""

import os

from playwright.sync_api import expect, sync_playwright

READY = "window.djust?.liveViewInstance?.viewMounted === true"


def test_a_write_in_one_browser_shows_in_the_other() -> None:
    url = os.getenv("DJUST_BASE_URL", "http://127.0.0.1:8002") + "/demos/live-query/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("DJUST_BROWSER_CHANNEL"))
        try:
            # A context each: separate sessions, as two people have.
            writer, reader = (browser.new_context().new_page() for _ in range(2))
            for page in (writer, reader):
                page.goto(url)
                page.wait_for_function(READY)
            rows = reader.locator("tbody tr[id]")
            newest = rows.first.get_attribute("id") if rows.count() else None

            writer.get_by_role("button", name="Add a sample request").click()

            added = writer.locator("tbody tr[id]").first
            if newest:
                expect(added).not_to_have_id(newest)
            else:
                expect(added).to_be_visible()
            row_id = added.get_attribute("id")
            expect(reader.locator(f"#{row_id}")).to_be_visible()
        finally:
            browser.close()


if __name__ == "__main__":
    test_a_write_in_one_browser_shows_in_the_other()
