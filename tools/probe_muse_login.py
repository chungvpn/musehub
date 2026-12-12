"""Probe: does the production selector list find muse.ai's login form?

Runs inside the MuseHub container against the real page, using the very same
selectors and launch flags the email-login feature uses. It does NOT submit
anything, so no mail is sent and no account is touched.

    docker compose exec -T musehub python /tmp/probe.py
"""
import asyncio
import json

from playwright.async_api import async_playwright

from app.muse.browser_login import (
    CONTINUE_SELECTORS,
    IDENTIFIER_SELECTORS,
    LAUNCH_ARGS,
    LOGIN_URL,
    LINUX_USER_AGENT,
    WEBDRIVER_INIT_SCRIPT,
    _wait_visible,
)


async def main() -> None:
    out = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=list(LAUNCH_ARGS))
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900}, user_agent=LINUX_USER_AGENT,
            locale="zh-TW")
        await context.add_init_script(WEBDRIVER_INIT_SCRIPT)
        page = await context.new_page()
        try:
            resp = await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            out["http_status"] = resp.status if resp else None
            out["title"] = await page.title()
            ident = await _wait_visible(page, IDENTIFIER_SELECTORS, 35000)
            cont = await _wait_visible(page, CONTINUE_SELECTORS, 15000)
            out["identifier_selector"] = ident
            out["continue_selector"] = cont
            out["identifier_visible"] = bool(ident)
            out["continue_visible"] = bool(cont)
            out["placeholder"] = await page.evaluate(
                "document.querySelector('input') ? document.querySelector('input').placeholder : null")
            out["lang"] = await page.evaluate("document.documentElement.lang")
            await page.screenshot(path="/tmp/muse_login_probe.png")
            out["screenshot"] = "/tmp/muse_login_probe.png"
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
        await browser.close()
    print(json.dumps(out, ensure_ascii=False, indent=1))


asyncio.run(main())
