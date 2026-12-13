"""Manual check for v1.4.3: the window must catch up after a LAN switch / foreground.

Runs a real MuseHub server and a real Chromium (Playwright), then:

1. replaces EventSource with a stream that looks OPEN but never delivers (what a
   suspended WebView2 socket leaves behind), posts a message from another client,
   and expects the window to pull it in — and to open a fresh stream — once it
   comes back to the foreground;
2. stubs the desktop LAN endpoints, opens the switch while the stream is healthy,
   and expects the stream to be rebuilt even though it still looked open.

    PLAYWRIGHT_BROWSERS_PATH=... python3 tools/check_client_sync.py

CI cannot run this (no Chromium in the Windows job); tests/test_client_sync.py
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
PASSWORD = "sync-check-pin"

STALLED_SSE = """
(() => {
  window.__es = { created: 0 };
  class StalledEventSource {
    constructor(url) { this.url = url; this.readyState = 1; window.__es.created += 1; }
    addEventListener() {}
    close() { this.readyState = 2; }
    set onopen(_fn) {}
    set onerror(_fn) {}
  }
  window.EventSource = StalledEventSource;
})();
"""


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


def wait_until(page, predicate, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(100)
    return predicate()


def count(hits, path):
    return len([u for u in hits if u.split("?")[0].endswith(path)])


def open_window(browser, base, init_script=None):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    if init_script:
        page.add_init_script(script=init_script)
    hits = []
    page.on("request", lambda req: hits.append(req.url))
    page.goto(base + "/", wait_until="domcontentloaded")
    page.fill("#login-password", PASSWORD)
    page.click("#login-btn")
    page.wait_for_selector("#app:not(.hidden)", timeout=15000)
    page.wait_for_selector("#chat-view:not(.hidden)", timeout=10000)
    return ctx, page, hits


def check_stalled_stream(browser, base, api, room_id):
    ctx, page, hits = open_window(browser, base, init_script=STALLED_SSE)
    failures = []
    try:
        page.wait_for_timeout(300)
        log(f"streams opened so far: {page.evaluate('window.__es.created')}")
        api.call("POST", f"/api/rooms/{room_id}/messages", {"text": "從手機傳來的訊息"})
        page.wait_for_timeout(300)
        if page.locator(".bubble", has_text="從手機傳來的訊息").count() != 0:
            failures.append("the stalled window showed a message it never received")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        if not wait_until(page, lambda: page.locator(
                ".msg-row.user .bubble", has_text="從手機傳來的訊息").count() == 1):
            failures.append("foreground did not pull in the missed message")
        if page.evaluate("window.__es.created") != 2:
            failures.append("the stalled stream was not rebuilt")
        if page.locator(".msg-row .bubble", has_text="從手機傳來的訊息").count() != 1:
            failures.append("the catch-up duplicated the message")
        log(f"streams after foreground: {page.evaluate('window.__es.created')}")
        log(f"room refreshes: {count(hits, '/api/rooms')}")
    finally:
        ctx.close()
    return failures


def check_lan_switch(browser, base, api, room_id):
    ctx, page, hits = open_window(browser, base)
    failures = []
    lan = {"posted": False}

    def me(route):
        res = route.fetch()
        body = res.json()
        body["desktop"] = True
        route.fulfill(response=res, json=body)

    def on_lan(route):
        if route.request.method == "POST":
            lan["posted"] = True
            route.fulfill(json={"desktop": True, "lan_enabled": True, "switching": True,
                                "pending_lan_enabled": True, "host": "127.0.0.1",
                                "port": 8080, "local_url": "http://127.0.0.1:8080",
                                "lan_url": "", "lan_ip": "", "error": ""})
        else:
            route.fulfill(json={"desktop": True, "lan_enabled": True, "switching": False,
                                "pending_lan_enabled": None, "host": "0.0.0.0",
                                "port": 8080, "local_url": "http://127.0.0.1:8080",
                                "lan_url": "http://192.168.1.23:8080",
                                "lan_ip": "192.168.1.23", "error": ""})

    try:
        page.route("**/api/me", me)
        page.route("**/api/desktop/lan", on_lan)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#app:not(.hidden)", timeout=15000)
        page.wait_for_selector("#chat-view:not(.hidden)", timeout=10000)
        page.wait_for_timeout(400)

        api.call("POST", f"/api/rooms/{room_id}/messages", {"text": "還有在線上嗎"})
        if not wait_until(page, lambda: page.locator(
                ".msg-row.user .bubble", has_text="還有在線上嗎").count() == 1):
            failures.append("the healthy stream did not deliver a message")

        events_before = count(hits, "/api/events")
        rooms_before = count(hits, "/api/rooms")
        page.click("#btn-settings")
        page.wait_for_selector("#lan-section:not([hidden])", timeout=5000)
        page.evaluate("document.querySelector('#lan-toggle').click()")

        if not wait_until(page, lambda: lan["posted"], 5):
            failures.append("the LAN switch never posted")
        if not wait_until(page, lambda: count(hits, "/api/events") > events_before, 8):
            failures.append("the stream was not rebuilt after the listener was rebound")
        if not wait_until(page, lambda: count(hits, "/api/rooms") > rooms_before, 8):
            failures.append("the room list was not refreshed after the switch")
        log(f"streams: {events_before} -> {count(hits, '/api/events')}")
        log(f"room refreshes: {rooms_before} -> {count(hits, '/api/rooms')}")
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
    env.update({"HUB_PASSWORD": PASSWORD, "HUB_SECRET": "sync-check-secret",
                "MUSEHUB_DB": str(Path(tmp) / "sync.db")})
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
        bot = api.call("POST", "/api/bots", {"name": "SyncEcho", "kind": "demo",
                                             "enabled": False})["bot"]
        room_id = api.call("POST", "/api/rooms", {"kind": "direct", "bot_id": bot["id"]})["room"]["id"]

        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                print("1. stalled stream, then back to the foreground", flush=True)
                failures += check_stalled_stream(browser, base, api, room_id)
                print("2. LAN switch while the stream is healthy", flush=True)
                failures += check_lan_switch(browser, base, api, room_id)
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
    print("\nOK: the window rebuilt its stream and caught up in both cases.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
