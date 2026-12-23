#!/usr/bin/env python3
"""Real-browser check that a moved list item keeps its iframe, focus and scroll.

Applies a keyed reorder with the real ``client.js`` in headless Chromium (133
or later has ``moveBefore()``), and checks that the moved item's iframe did not
load again, its input kept focus without a blur event and kept its selection,
and its scroll position stayed. The same batch without ``moveBefore()`` must
still end in the same order.

    pip install playwright && playwright install chromium
    python tests/playwright/test_move_before.py

``CHROMIUM_EXECUTABLE`` optionally names a Chromium binary. Exits 0 on success.
Not part of the CI suite (see README.md).
"""

import asyncio
import os
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
CLIENT = ROOT / "python" / "djust" / "static" / "djust" / "client.js"

PAGE = """<!DOCTYPE html><div dj-root dj-view="v"><ul dj-id="P">
<li dj-id="a">a</li><li dj-id="b">b</li>
<li dj-id="c"><input dj-id="ci" value="hello"><iframe dj-id="cf" srcdoc="<p>x</p>"></iframe>
<div dj-id="cs" style="height:40px;overflow:auto"><p dj-id="cp" style="height:400px">t</p></div></li>
</ul></div>"""

RUN = """async () => {
    const wait = (ms) => new Promise((done) => setTimeout(done, ms));
    const frame = document.querySelector('iframe'), input = document.querySelector('input');
    const box = document.querySelector('[dj-id=cs]');
    const seen = { loads: 0, blurs: 0 };
    frame.addEventListener('load', () => seen.loads++);
    input.addEventListener('blur', () => seen.blurs++);
    input.focus(); input.setSelectionRange(1, 3); box.scrollTop = 77;
    await wait(50);
    window.djust._applyPatches([
        { type: 'MoveChild', path: [0], d: 'P', from: 2, to: 0, child_d: 'c' },
        { type: 'MoveChild', path: [0], d: 'P', from: 0, to: 2, child_d: 'a' },
    ]);
    await wait(200);
    return { ...seen, order: [...document.querySelectorAll('li')].map((l) => l.getAttribute('dj-id')).join(''),
        focused: document.activeElement === input, selection: [input.selectionStart, input.selectionEnd],
        scroll: box.scrollTop };
}"""


async def run(browser, modern):
    page = await browser.new_page()
    await page.set_content(PAGE)
    if not modern:
        await page.evaluate("delete Element.prototype.moveBefore")
    await page.add_script_tag(path=str(CLIENT))
    await page.wait_for_timeout(200)
    result = await page.evaluate(RUN)
    await page.close()
    return result


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None
        )
        modern, old = await run(browser, True), await run(browser, False)
        await browser.close()
    print("with moveBefore():   ", modern)
    print("without moveBefore():", old)
    assert modern == {
        "loads": 0,
        "blurs": 0,
        "order": "cba",
        "focused": True,
        "selection": [1, 3],
        "scroll": 77,
    }
    assert old["order"] == "cba" and old["loads"] >= 1


if __name__ == "__main__":
    asyncio.run(main())
    print("OK")
