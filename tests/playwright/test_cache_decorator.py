#!/usr/bin/env python3
"""
Test @cache decorator functionality using Playwright
"""

import asyncio
import sys
from playwright.async_api import async_playwright


async def test_cache():
    """Test the @cache decorator with automated browser testing"""

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()

        # Track console logs
        console_logs = []
        page.on("console", lambda msg: console_logs.append(msg.text))

        # Navigate to cache test page
        print("📄 Loading cache test page: http://localhost:8002/tests/cache/")
        await page.goto("http://localhost:8002/tests/cache/", wait_until="domcontentloaded")

        # Wait for the automated tests to finish. Each step waits for the
        # previous search to settle, so a slow server stretches the run
        # rather than reordering it.
        print("⏳ Waiting for automated cache tests to complete...")
        for _ in range(120):
            if any("=== Tests Complete ===" in log for log in console_logs):
                break
            await asyncio.sleep(0.5)

        # laptop, nothing, laptop, mouse, nothing: five searches, each shown by
        # the page in turn, and ``search`` ran for the three different ones.
        steps = [log for log in console_logs if "[CacheTest]" in log]
        server_calls = (await page.inner_text("#server-calls-display")).strip()
        shown = len([log for log in steps if "shown=true" in log])

        print("\n📊 Cache Test Results:")
        for log in steps:
            print(f"  {log}")

        success = shown == 5 and server_calls == "3"
        print(
            f"\n{'✅ PASS' if success else '❌ FAIL'}: "
            f"{shown} of 5 searches shown, {server_calls} server calls (expected 3)"
        )

        if not success:
            print("\n🔍 Full console output (last 50 lines):")
            for log in console_logs[-50:]:
                print(f"  {log}")

        await browser.close()
        return success


if __name__ == "__main__":
    try:
        success = asyncio.run(test_cache())
        sys.exit(0 if success else 1)
    except Exception as e:
        print(f"\n❌ Test error: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)
