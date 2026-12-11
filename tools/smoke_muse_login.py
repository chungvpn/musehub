"""One-shot check: Playwright Chromium in the MuseHub container can load muse.ai.

Run inside the container:  docker compose exec -T musehub python /tmp/smoke.py
Prints a single JSON line; no credentials are touched.
"""
import asyncio
import json

from playwright.async_api import async_playwright

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


async def main() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900}, user_agent=UA, locale="zh-TW")
        page = await context.new_page()
        result = {}
        try:
            resp = await page.goto("https://muse.ai/", wait_until="domcontentloaded",
                                   timeout=60000)
            result["http_status"] = resp.status if resp else None
            result["title"] = await page.title()
            field = await page.wait_for_selector(
                'input[placeholder*="Mobile number or email" i]', timeout=40000)
            result["identifier_found"] = bool(field)
            btn = await page.query_selector('button:has-text("Continue")')
            result["continue_found"] = bool(btn)
            result["url"] = page.url
        except Exception as exc:  # report, do not raise, so the log stays readable
            result["error"] = f"{type(exc).__name__}: {exc}"
        await browser.close()
        print(json.dumps(result, ensure_ascii=False))


asyncio.run(main())
