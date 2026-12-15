"""Manual check for v1.4.4: 定時討論 (scheduled discussions) in a real browser.

Runs a real MuseHub server plus a real Chromium (Playwright) and walks the
whole user-visible flow in a group room with two demo bots:

1. ⏰ 打開「定時討論」→ 空清單；
2. 新增一個每天 09:00 的排程 → 清單出現「每天 09:00」與下次時間；
3. 按 ▶ 立即執行 → 內容送進聊天室、兩個機器人各回一次（SSE 即時送達）；
4. 暫停再啟用 → 徽章、⏰ 小圓點跟著變；
5. 編輯成「每隔 30 分鐘」→ 摘要跟著變；
6. 刪除 → 清單回到空。

    PLAYWRIGHT_BROWSERS_PATH=... python3 tools/check_schedules.py

CI cannot run this (no Chromium in the Windows job); tests/test_schedules.py
holds the same behaviour in source form.
"""

import faulthandler
import http.cookiejar
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "sched-check-pin"
SHOTS = Path(os.getenv("SCHEDULE_CHECK_SHOTS") or (ROOT / "out" / "schedules-check"))
PROMPT = "@all 討論今天重點"


def log(msg):
    print(f"  {msg}", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Api:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("X-MuseHub", "1")
        if data:
            req.add_header("Content-Type", "application/json")
        with self.opener.open(req, timeout=20) as res:
            raw = res.read()
        return json.loads(raw) if raw else {}


def wait_until(page, predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(100)
    return predicate()


def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{name}.png"
    page.screenshot(path=str(path), full_page=False)
    log(f"screenshot {path}")


def open_window(browser, base, viewport):
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    page.goto(base + "/", wait_until="domcontentloaded")
    page.fill("#login-password", PASSWORD)
    page.click("#login-btn")
    page.wait_for_selector("#app:not(.hidden)", timeout=15000)
    # 手機寬度不會自動開對話（雙欄配置只在桌機自動選第一個）。
    if page.locator("#chat-view:not(.hidden)").count() == 0:
        page.locator(".room-item").first.click()
    page.wait_for_selector("#chat-view:not(.hidden)", timeout=10000)
    return ctx, page


def run(viewport, label):
    browser, base, api, room = STATE
    failures = []
    ctx, page = open_window(browser, base, viewport)
    try:
        page.wait_for_timeout(500)
        log(f"[{label}] ⏰ 按鈕 {'有' if page.locator('#btn-schedule').count() else '沒有'}")
        page.click("#btn-schedule")
        page.wait_for_selector("#modal .sched-list", timeout=5000)
        if page.locator("#modal").get_attribute("aria-modal") != "true":
            failures.append("the schedules modal did not open")
        if not page.locator("#modal .sched-empty", has_text="還沒有排程").count():
            failures.append("the empty state is missing on a fresh room")
        shot(page, f"{label}-1-empty")

        # 2. 新增
        page.click("#modal .btn.primary")
        page.wait_for_selector("#modal .sched-prompt-input", timeout=5000)
        page.fill("#modal .sched-prompt-input", PROMPT)
        page.fill("#modal .sched-name-input", "盤前討論")
        page.select_option("#modal .sched-type", "daily")
        page.fill("#modal .sched-time", "09:00")
        shot(page, f"{label}-2-form")
        page.click("#modal .form-actions .btn.primary")
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text="每天 09:00").count() == 1):
            failures.append("the new schedule does not read 每天 09:00")
        if not page.locator("#modal .sched-prompt", has_text=PROMPT).count():
            failures.append("the prompt is not shown in the list")
        if not page.locator("#modal .sched-meta", has_text="下次").count():
            failures.append("the next run time is not shown")
        shot(page, f"{label}-3-list")

        # 3. 立即執行
        page.click("#modal .sched-acts .btn")
        if not wait_until(page, lambda: page.locator(
                ".msg-row.user .bubble", has_text=PROMPT).count() == 1):
            failures.append("▶ did not put the prompt into the chat")
        replies = page.locator(".msg-row.bot .bubble")
        if not wait_until(page, lambda: replies.count() >= 4, 15):
            failures.append(f"▶ produced {replies.count()} replies, expected 4 (@all two rounds)")
        log(f"[{label}] 立即執行的回覆數：{replies.count()}")
        shot(page, f"{label}-4-fired")

        # 4. 暫停 / 啟用（清單在 ▶ 之後還開著）
        page.wait_for_selector("#modal .sched-acts", timeout=8000)
        page.click("#modal .sched-acts .btn:nth-child(2)")  # 暫停
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-badge", has_text="暫停").count() == 1):
            failures.append("暫停 did not stick")
        page.click("#modal .sched-acts .btn:nth-child(2)")  # 啟用
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-badge", has_text="啟用").count() == 1):
            failures.append("啟用 did not stick")
        shot(page, f"{label}-5-toggled")

        # 5. 編輯成 interval
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        page.select_option("#modal .sched-type", "interval")
        page.fill("#modal .sched-interval", "30")
        page.click("#modal .form-actions .btn.primary")
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text="每 30 分鐘").count() == 1):
            failures.append("editing to 每隔 30 分鐘 did not stick")
        shot(page, f"{label}-6-interval")

        # 6. 刪除
        page.once("dialog", lambda d: d.accept())
        page.click("#modal .sched-acts .btn.danger")
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-empty", has_text="還沒有排程").count() == 1):
            failures.append("刪除 did not remove the row")
        page.screenshot(path=str(SHOTS / f"{label}-7-deleted.png"))
    finally:
        ctx.close()
    return failures


def main():
    faulthandler.dump_traceback_later(240, repeat=True)
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(SystemExit("watchdog: hung")))
    signal.alarm(240)

    tmp = tempfile.mkdtemp()
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k != "MUSEHUB_NO_AUTOAPP"}
    env.update({"HUB_PASSWORD": PASSWORD, "HUB_SECRET": "sched-check-secret",
                "MUSEHUB_DB": str(Path(tmp) / "sched.db"), "HUB_SCHEDULE_TICK": "1"})
    logfile = open(Path(tmp) / "server.log", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=logfile, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    failures = []
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=2)
                break
            except Exception:
                time.sleep(0.3)
        api = Api(base)
        api.call("POST", "/api/login", {"password": PASSWORD})
        bots = [api.call("POST", "/api/bots", {"name": f"{n}", "kind": "demo",
                                              "emoji": "🐣"})["bot"]
                for n in ("Alpha", "Beta")]
        room = api.call("POST", "/api/rooms", {"kind": "group", "name": "討論室",
                                              "member_ids": [b["id"] for b in bots],
                                              "auto_mode": "discuss"})["room"]

        global STATE
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                STATE = (browser, base, api, room)
                print("1. 桌面視窗（1280x800）", flush=True)
                failures += run({"width": 1280, "height": 800}, "desktop")
                print("2. 手機寬度（390x844，iPhone 直向）", flush=True)
                failures += run({"width": 390, "height": 844}, "mobile")
            finally:
                browser.close()
    finally:
        signal.alarm(0)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        logfile.close()

    if failures:
        print("\nFAILED:\n  - " + "\n  - ".join(failures), flush=True)
        return 1
    print("\nOK: 定時討論的新增／執行／暫停／編輯／刪除在桌面與手機寬度都正常。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
