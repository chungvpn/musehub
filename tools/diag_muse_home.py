"""Diagnostic: what does headless Chromium actually see on muse.ai?"""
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
        out = {}
        try:
            resp = await page.goto("https://muse.ai/", wait_until="domcontentloaded",
                                   timeout=60000)
            out["status"] = resp.status if resp else None
            await page.wait_for_timeout(15000)
            out["url"] = page.url
            out["title"] = await page.title()
            out["inputs"] = await page.evaluate("""() => [...document.querySelectorAll('input')].map(el => ({
                type: el.type, name: el.name, placeholder: el.placeholder,
                aria: el.getAttribute('aria-label'), visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
            }))""")
            out["buttons"] = await page.evaluate("""() => [...document.querySelectorAll('button')].slice(0, 25).map(el => ({
                text: (el.innerText || '').trim().slice(0, 40), visible: !!(el.offsetWidth || el.offsetHeight)
            }))""")
            out["body_text"] = (await page.evaluate("document.body.innerText") or "")[:600]
            out["frames"] = [f.url for f in page.frames]
            out["auth_pane"] = await page.evaluate(
                "!!document.querySelector('[data-testid=native-auth-access-pane]')")
            await page.screenshot(path="/tmp/muse_home.png", full_page=False)
            html = await page.content()
            out["html_len"] = len(html)
            out["html_head"] = html[:300]
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
        await browser.close()
        print(json.dumps(out, ensure_ascii=False, indent=1))


asyncio.run(main())
