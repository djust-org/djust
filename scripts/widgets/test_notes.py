"""Browser contract checks for the prebuilt notes asset."""

from pathlib import Path
from unittest import TestCase, main

from playwright.sync_api import expect, sync_playwright

ASSET = Path(__file__).resolve().parents[2] / "python/djust/static/djust/widgets/notes.js"
ORIGIN = "http://notes-widget.test"


class NotesWidgetTest(TestCase):
    def setUp(self):
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        self.page = page = browser.new_page()
        self.console = []
        self.errors = []
        page.on("console", lambda message: self.console.append(message.type))
        page.on("pageerror", lambda error: self.errors.append(type(error).__name__))
        page.route("**/*", lambda route: route.abort())
        page.route(
            f"{ORIGIN}/",
            lambda route: route.fulfill(
                headers={
                    "Content-Type": "text/html",
                    "Content-Security-Policy": (
                        "default-src 'none'; script-src 'self'; require-trusted-types-for 'script'"
                    ),
                },
                body=(
                    '<main><div id="mount"><span>Existing child</span></div>'
                    '<div id="second"></div></main><script src="/notes.js"></script>'
                ),
            ),
        )
        page.route(f"{ORIGIN}/notes.js", lambda route: route.fulfill(path=ASSET))
        page.add_init_script("""
            window.registrations = new Map();
            window.djust = {
                widgets: {
                    register(name, adapter) { registrations.set(name, adapter); }
                }
            };
            window.calls = [];
            window.mountNotes = (selector, props) => registrations.get('notes-editor').mount(
                document.querySelector(selector),
                props,
                { emit(action, payload) {
                    calls.push([action, payload]);
                    return new Promise((resolve, reject) => {
                        window.finishSave = resolve;
                        window.failSave = reject;
                    });
                } },
            );
        """)
        page.goto(f"{ORIGIN}/")
        self.assertEqual(page.evaluate("Array.from(registrations.keys())"), ["notes-editor"])

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.assertEqual(self.console, [])

    def test_defaults_and_prop_updates_preserve_the_draft(self):
        page = self.page
        page.evaluate("window.editor = mountNotes('#mount', {})")
        draft = page.get_by_role("textbox", name="Notes draft", exact=True)
        expect(draft).to_have_value("")
        expect(page.get_by_text("Server revision", exact=False)).to_have_count(0)
        draft.fill("local draft")
        page.evaluate("window.originalDraft = document.querySelector('#mount textarea')")
        page.evaluate("editor.update({ label: '<Work>', text: 'server copy', revision: 2 })")
        draft = page.get_by_role("textbox", name="<Work> draft", exact=True)
        expect(draft).to_have_value("local draft")
        expect(draft).to_be_focused()
        expect(page.get_by_text("Server revision 2", exact=True)).to_be_visible()
        self.assertTrue(draft.evaluate("node => node === originalDraft"))

        page.evaluate(
            "window.secondEditor = mountNotes('#second', { label: 'Other', text: 'seed' })"
        )
        second = page.get_by_role("textbox", name="Other draft", exact=True)
        expect(second).to_have_value("seed")
        self.assertNotEqual(draft.get_attribute("id"), second.get_attribute("id"))
        page.evaluate("editor.destroy()")
        expect(second).to_have_value("seed")
        page.evaluate("document.querySelector('#second').remove(); secondEditor.destroy()")

    def test_save_reports_outcomes_and_ignores_completion_after_destroy(self):
        page = self.page
        page.evaluate("window.editor = mountNotes('#mount', { text: 'seed' })")
        draft = page.get_by_role("textbox", name="Notes draft", exact=True)
        save = page.get_by_role("button", name="Save", exact=True)
        status = page.get_by_role("status")

        draft.fill("a <tag>\nsecond line")
        save.click()
        expect(save).to_be_disabled()
        expect(status).to_have_text("Saving…")
        save.dispatch_event("click")
        self.assertEqual(page.evaluate("calls"), [["save", {"text": "a <tag>\nsecond line"}]])
        page.evaluate("finishSave({ status: 'ok' })")
        expect(status).to_have_text("Saved")

        save.click()
        page.evaluate("finishSave({ status: 'rejected', error: 'private detail' })")
        expect(status).to_have_text("Save rejected")
        save.click()
        page.evaluate("failSave(new Error('private detail'))")
        expect(status).to_have_text("Save failed")

        save.click()
        page.evaluate("""async () => {
            const finishOldSave = finishSave;
            await editor.destroy();
            editor.destroy();
            editor.update({ label: 'Retired' });
            window.editor = mountNotes('#mount', { text: 'fresh draft' });
            finishOldSave({ status: 'ok' });
        }""")
        expect(draft).to_have_value("fresh draft")
        expect(status).to_have_text("")
        expect(save).to_be_enabled()
        page.evaluate("editor.destroy()")
        expect(page.locator("#mount")).to_have_text("Existing child")
        expect(draft).to_have_count(0)


if __name__ == "__main__":
    main()
