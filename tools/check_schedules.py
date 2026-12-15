"""Manual check for v1.4.7: 定時討論 (scheduled discussions) in a real browser.

Runs a real MuseHub server plus a real Chromium (Playwright) and walks the
whole user-visible flow in a group room with two demo bots:

1. ⏰ 打開「定時討論」→ 空清單；
2. 新增一個每天 09:00 的排程，有效區間 08:00–10:00、2027/1/5–2027/1/9
   → 清單出現「每天 09:00（08:00–10:00・2027/1/5–2027/1/9）」與下次時間；
3. 日期反過來（結束早於開始）→ 一行短提示，不會存進去；
4. 按 ▶ 立即執行 → 內容送進聊天室、兩個機器人各回一次（SSE 即時送達）；
5. 暫停再啟用 → 徽章、⏰ 小圓點跟著變；
6. 編輯成「每隔 30 分鐘」＋時段 09:00–13:30 → 摘要變成
   「每 30 分鐘（09:00–13:30・2027/1/5–2027/1/9）」；
6b. 同一張表裡的「執行日」：上班日（週一到週五）→「週一到週五 每 30 分鐘…」、
    自選星期（二、四）→「每週二、四 每 30 分鐘…」、全不選→一行短提示、每天→
    摘要回到沒有執行日；編輯時會把已存的執行日還原；
7. 刪除 → 清單回到空。
8. v1.4.7：清單關著時，從 API 製造 schedules.changed（等於排程觸發）→
   彈窗必須保持關閉、DOM 裡不能留 .sched-list；清單開著時則要即時重畫。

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
WIN_START, WIN_END = "08:00", "10:00"
DATE_FROM, DATE_TO = "2027-01-05", "2027-01-09"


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


def chip_on(page, mode):
    """「執行日」三顆膠囊裡，這一顆是不是選中的那一顆。"""
    node = page.locator(f'#modal .sched-daymode button[data-mode="{mode}"]')
    if node.count() != 1:
        return False
    return "on" in (node.get_attribute("class") or "").split()


def pick_day_chip(page, mode):
    page.click(f'#modal .sched-daymode button[data-mode="{mode}"]')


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

        # 2. 新增（含有效區間：每日時段＋日期區間）
        page.click("#modal .btn.primary")
        page.wait_for_selector("#modal .sched-prompt-input", timeout=5000)
        page.fill("#modal .sched-prompt-input", PROMPT)
        page.fill("#modal .sched-name-input", "盤前討論")
        page.select_option("#modal .sched-type", "daily")
        page.fill("#modal .sched-time", "09:00")
        if page.locator("#modal .sched-win-start").count() != 1:
            failures.append("the 每日時段 inputs are missing")
        if page.locator("#modal .sched-start-date").count() != 1:
            failures.append("the 日期區間 inputs are missing")
        page.fill("#modal .sched-win-start", WIN_START)
        page.fill("#modal .sched-win-end", WIN_END)
        page.fill("#modal .sched-start-date", DATE_FROM)
        page.fill("#modal .sched-end-date", DATE_TO)
        shot(page, f"{label}-2-form")
        # 3. 日期反過來要先被擋住（一行短提示，不存）
        page.fill("#modal .sched-end-date", "2027-01-01")
        page.click("#modal .form-actions .btn.primary")
        if not wait_until(page, lambda: page.locator(
                "#toast", has_text="結束日期不可早於開始日期").count() == 1):
            failures.append("an inverted date range was not refused")
        shot(page, f"{label}-2b-bad-dates")
        page.fill("#modal .sched-end-date", DATE_TO)
        page.click("#modal .form-actions .btn.primary")
        wanted = f"每天 09:00（{WIN_START}–{WIN_END}・2027/1/5–2027/1/9）"
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text=wanted).count() == 1):
            failures.append(f"the new schedule does not read {wanted}")
        if not page.locator("#modal .sched-prompt", has_text=PROMPT).count():
            failures.append("the prompt is not shown in the list")
        if not page.locator("#modal .sched-meta", has_text="下次").count():
            failures.append("the next run time is not shown")
        log(f"[{label}] 清單：{page.locator('#modal .sched-title').inner_text()}")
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

        # 5. 編輯成 interval（時段換成 09:00–13:30，跨夜另測）
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        if page.input_value("#modal .sched-win-start") != WIN_START:
            failures.append("editing did not keep the 每日時段")
        if page.input_value("#modal .sched-end-date") != DATE_TO:
            failures.append("editing did not keep the 日期區間")
        page.select_option("#modal .sched-type", "interval")
        page.fill("#modal .sched-interval", "30")
        page.fill("#modal .sched-win-start", "09:00")
        page.fill("#modal .sched-win-end", "13:30")
        shot(page, f"{label}-6a-form-interval")
        page.click("#modal .form-actions .btn.primary")
        wanted = "每 30 分鐘（09:00–13:30・2027/1/5–2027/1/9）"
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text=wanted).count() == 1):
            failures.append("editing to 每 30 分鐘 with a window did not stick")
        log(f"[{label}] 清單：{page.locator('#modal .sched-title').inner_text()}")
        shot(page, f"{label}-6-interval")

        # 5b. 跨夜時段也存得起來
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        page.fill("#modal .sched-win-start", "21:30")
        page.fill("#modal .sched-win-end", "04:00")
        page.click("#modal .form-actions .btn.primary")
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text="21:30–04:00").count() == 1):
            failures.append("an overnight window did not stick")
        shot(page, f"{label}-6b-overnight")

        # 5b-2. 執行日：上班日（週一到週五）→ 週末不跑
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        if not page.locator("#modal .sched-daymode button").count() == 3:
            failures.append("the 執行日 chips are missing from the interval form")
        if not chip_on(page, "all"):
            failures.append("a plain interval schedule should start on 每天")
        if page.locator("#modal .sched-int-days:not(.hidden)").count():
            failures.append("the 一～日 boxes show before 自選星期 is picked")
        page.fill("#modal .sched-win-start", "09:00")
        page.fill("#modal .sched-win-end", "13:30")
        pick_day_chip(page, "workdays")
        shot(page, f"{label}-6d-workdays-form")
        page.click("#modal .form-actions .btn.primary")
        wanted = "週一到週五 每 30 分鐘（09:00–13:30・2027/1/5–2027/1/9）"
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text=wanted).count() == 1):
            failures.append(f"上班日 did not read {wanted}")
        log(f"[{label}] 清單：{page.locator('#modal .sched-title').inner_text()}")
        shot(page, f"{label}-6e-workdays")

        # 5b-3. 編輯時還原執行日；自選星期（二、四）要能挑，空的不給存
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        if not chip_on(page, "workdays"):
            failures.append("editing did not bring back the saved 上班日")
        pick_day_chip(page, "custom")
        if page.locator("#modal .sched-int-days:not(.hidden)").count() != 1:
            failures.append("自選星期 did not reveal the 一～日 boxes")
        for day in ("1", "3", "5"):
            page.uncheck(f'#modal .sched-int-days input[value="{day}"]')
        shot(page, f"{label}-6f-custom-form")
        # 全部取消 → 一行短提示，不存
        page.uncheck('#modal .sched-int-days input[value="2"]')
        page.uncheck('#modal .sched-int-days input[value="4"]')
        page.click("#modal .form-actions .btn.primary")
        if not wait_until(page, lambda: page.locator(
                "#toast", has_text="請選至少一天").count() == 1):
            failures.append("picking 自選星期 with no day was not refused")
        page.check('#modal .sched-int-days input[value="2"]')
        page.check('#modal .sched-int-days input[value="4"]')
        page.click("#modal .form-actions .btn.primary")
        wanted = "每週二、四 每 30 分鐘（09:00–13:30・2027/1/5–2027/1/9）"
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text=wanted).count() == 1):
            failures.append(f"自選星期二、四 did not read {wanted}")
        log(f"[{label}] 清單：{page.locator('#modal .sched-title').inner_text()}")
        shot(page, f"{label}-6g-custom")

        # 5b-4. 改回每天：摘要不再帶執行日
        page.click("#modal .sched-acts .btn:nth-child(3)")
        page.wait_for_selector("#modal .sched-type", timeout=5000)
        if not chip_on(page, "custom"):
            failures.append("editing did not bring back the saved 自選星期")
        pick_day_chip(page, "all")
        page.click("#modal .form-actions .btn.primary")
        wanted = "每 30 分鐘（09:00–13:30・2027/1/5–2027/1/9）"
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-title", has_text=wanted).count() == 1):
            failures.append("going back to 每天 did not drop the execution days")
        shot(page, f"{label}-6h-everyday")

        # 5c. 過了結束日期的排程：清單上以「已結束」呈現，不再有下次時間
        browser_api = STATE[2]
        expired = browser_api.call("POST", f"/api/rooms/{STATE[3]['id']}/schedules", {
            "prompt": "@all 早就結束", "name": "過期", "schedule_type": "daily",
            "time_hhmm": "09:00", "end_date": "2020-01-01"})["schedule"]
        page.click("#modal .form-actions .btn.ghost")  # 關閉
        page.click("#btn-schedule")
        page.wait_for_selector("#modal .sched-list", timeout=5000)
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-badge", has_text="已結束").count() == 1):
            failures.append("an expired schedule does not read 已結束")
        if not page.locator("#modal .sched-meta", has_text="已超過截止日期").count():
            failures.append("an expired schedule does not say why it finished")
        shot(page, f"{label}-6c-expired")
        # 清掉，讓後面「刪除」仍然回到空清單
        browser_api.call("DELETE", f"/api/schedules/{expired['id']}")
        page.click("#modal .form-actions .btn.ghost")
        page.click("#btn-schedule")
        page.wait_for_selector("#modal .sched-row", timeout=5000)

        # 6. 刪除
        page.once("dialog", lambda d: d.accept())
        page.click("#modal .sched-acts .btn.danger")
        if not wait_until(page, lambda: page.locator(
                "#modal .sched-empty", has_text="還沒有排程").count() == 1):
            failures.append("刪除 did not remove the row")
        page.screenshot(path=str(SHOTS / f"{label}-7-deleted.png"))

        # 7. v1.4.7：背景的排程變化不可以自己把彈窗彈出來（清單關著時）。
        #    先確認清單開著時仍會即時重畫，再關掉彈窗，從 API 製造 schedules.changed。
        bg1 = browser_api.call("POST", f"/api/rooms/{STATE[3]['id']}/schedules", {
            "prompt": "@all 背景觸發", "name": "背景一", "schedule_type": "daily",
            "time_hhmm": "08:00"})["schedule"]
        if not wait_until(page, lambda: page.locator("#modal .sched-row").count() == 1):
            failures.append("an open list stopped refreshing on schedules.changed")
        page.click("#modal .form-actions .btn.ghost")  # 關閉
        if not wait_until(page, lambda: page.locator(
                "#modal-backdrop:not(.hidden)").count() == 0):
            failures.append("關閉 did not hide the modal")
        if page.locator("#modal .sched-list").count():
            failures.append("closing the modal left its content in the DOM")
        # 排程觸發（或任何人改了排程）都會送這個事件，彈窗必須繼續關著。
        bg2 = browser_api.call("POST", f"/api/rooms/{STATE[3]['id']}/schedules", {
            "prompt": "@all 背景觸發二", "name": "背景二", "schedule_type": "daily",
            "time_hhmm": "08:30"})["schedule"]
        page.wait_for_timeout(1500)
        if page.locator("#modal-backdrop:not(.hidden)").count() != 0:
            failures.append("schedules.changed popped the modal open again")
        if page.locator("#modal .sched-list").count():
            failures.append("schedules.changed put the list back into the DOM")
        shot(page, f"{label}-8-no-popup")
        # 再打開一次：兩列都在，⏰ 小圓點也亮著（背景事件沒把功能弄壞）
        # 舊版會在這裡卡住（彈窗已被背景事件彈開、蓋住 ⏰），所以包起來記成失敗就好。
        try:
            page.click("#btn-schedule", timeout=5000)
        except Exception:
            failures.append("⏰ can't be clicked: a modal was popped open in the background")
            ctx.close()
            return failures
        page.wait_for_selector("#modal .sched-list", timeout=5000)
        if not wait_until(page, lambda: page.locator("#modal .sched-row").count() == 2):
            failures.append("the list does not show the two background schedules")
        if page.locator("#btn-schedule.has-schedules").count() != 1:
            failures.append("the ⏰ badge did not light up in the background")
        shot(page, f"{label}-9-after-background")
        for extra in (bg1, bg2):
            browser_api.call("DELETE", f"/api/schedules/{extra['id']}")
        page.click("#modal .form-actions .btn.ghost")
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
