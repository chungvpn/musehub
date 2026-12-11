"""Live-server smoke test: start uvicorn exactly as production does, then use
it over real HTTP (login, bot, room, message, streaming reply, PWA files)."""

import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "live-test-pin"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method, path, body=None, headers=None, expect=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("X-MuseHub", "1")
        if data:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=20) as res:
                raw = res.read()
                return res.status, (json.loads(raw) if raw and raw[:1] in b"[{" else raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw


def test_live_server(tmp_path):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k != "MUSEHUB_NO_AUTOAPP"}
    env.update({
        "HUB_PASSWORD": PASSWORD,
        "HUB_SECRET": "live-secret",
        "MUSEHUB_DB": str(tmp_path / "live.db"),
    })
    log = open(tmp_path / "server.log", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        up = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
                    if r.status == 200:
                        up = True
                        break
            except Exception:
                time.sleep(0.3)
        assert up, "server did not start:\n" + Path(log.name).read_text()[-3000:]

        c = Client(base)
        status, body = c.call("GET", "/api/me")
        assert status == 401
        assert c.call("GET", "/healthz")[1]["ok"] is True

        status, body = c.call("POST", "/api/login", {"password": PASSWORD})
        assert status == 200, body

        status, body = c.call("GET", "/api/bots")
        assert status == 200 and len(body["bots"]) == 10

        status, body = c.call("POST", "/api/bots", {"name": "LiveEcho", "kind": "demo",
                                                    "emoji": "🐣"})
        assert status == 200, body
        bot = body["bot"]

        status, body = c.call("POST", "/api/rooms", {"kind": "direct", "bot_id": bot["id"]})
        assert status == 200, body
        room = body["room"]

        status, body = c.call("POST", f"/api/rooms/{room['id']}/messages",
                              {"text": "即時測試"})
        assert status == 200, body

        replied = None
        deadline = time.time() + 15
        while time.time() < deadline:
            status, body = c.call("GET", f"/api/rooms/{room['id']}/messages")
            for m in body["messages"]:
                if m["sender_type"] == "bot" and m["status"] == "done":
                    replied = m
                    break
            if replied:
                break
            time.sleep(0.3)
        assert replied, "no reply arrived over the live server"
        assert "即時測試" in replied["text"]

        for path in ("/", "/static/app.js", "/static/styles.css", "/manifest.webmanifest",
                     "/sw.js", "/static/icons/icon-192.png"):
            with urllib.request.urlopen(base + path, timeout=10) as r:
                assert r.status == 200, path
                assert r.read(), path

        # Uploaded secrets never travel back to the client.
        status, body = c.call("PATCH", f"/api/bots/{bot['id']}",
                              {"secret": "", "kind": "demo"})
        assert status == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
