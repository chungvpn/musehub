"""Real-browser check of the 390×844 phone composer and image bubbles (v1.3.0).

Skipped when no Playwright browser is installed: the test is here to pin the
layout contract with real pixels, not to make ``pytest`` require a Chromium
download on every machine. Set ``MUSEHUB_SCREENSHOT_DIR`` to keep the PNGs.
"""

import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "browser-test-pin"

pytestmark = pytest.mark.skipif(
    os.environ.get("MUSEHUB_BROWSER_TEST") != "1",
    reason="set MUSEHUB_BROWSER_TEST=1 to run the real-Chromium layout test")


def make_png(width: int = 96, height: int = 96) -> bytes:
    """A visible solid-colour PNG, so a thumbnail is really on screen."""
    raw = b"".join(b"\x00" + bytes((255, 168, 64)) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = make_png()


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture()
def live_server(tmp_path):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k != "MUSEHUB_NO_AUTOAPP"}
    env.update({
        "HUB_PASSWORD": PASSWORD,
        "HUB_SECRET": "browser-secret",
        "MUSEHUB_DB": str(tmp_path / "browser.db"),
        "HUB_UPLOAD_DIR": str(tmp_path / "uploads"),
    })
    log = open(tmp_path / "server.log", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=2) as res:
                    if res.status == 200:
                        break
            except Exception:
                time.sleep(0.3)
        else:
            raise AssertionError("server did not start:\n"
                                 + Path(log.name).read_text()[-2000:])
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.mark.browser
def test_phone_composer_and_image_bubble(live_server, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception as exc:  # no browser binary / missing libs
        pytest.skip(f"Playwright browser unavailable: {exc}")

    shot_dir = Path(os.environ.get("MUSEHUB_SCREENSHOT_DIR") or tmp_path)
    shot_dir.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport={"width": 390, "height": 844},
                                  color_scheme="dark", device_scale_factor=2)
    page = context.new_page()
    try:
        page.goto(live_server + "/", wait_until="networkidle")
        page.fill("#login-password", PASSWORD)
        page.click("#login-btn")
        page.wait_for_selector("#app:not(.hidden)")

        bot = page.request.post(live_server + "/api/bots", data={
            "name": "看圖小幫手", "kind": "demo", "emoji": "🖼",
            "color": "#4FB0FF"}, headers={"X-MuseHub": "1"}).json()["bot"]
        room = page.request.post(live_server + "/api/rooms", data={
            "kind": "direct", "bot_id": bot["id"]},
            headers={"X-MuseHub": "1"}).json()["room"]
        assert room.get("id")

        page.goto(f"{live_server}/#room-{room['id']}", wait_until="networkidle")
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#chat-view:not(.hidden)")

        # The composer stays one row: attach + textarea + send on the same line.
        row = page.locator("#composer-row")
        send_box = page.locator("#btn-send").bounding_box()
        input_box = page.locator("#composer-input").bounding_box()
        attach_box = page.locator("#btn-attach").bounding_box()
        assert send_box and input_box and attach_box
        assert abs((send_box["y"] + send_box["height"] / 2)
                   - (input_box["y"] + input_box["height"] / 2)) < 12
        assert abs(input_box["y"] - attach_box["y"]) < 12
        assert send_box["x"] + send_box["width"] <= 390
        assert attach_box["x"] >= 0
        assert row.bounding_box()["width"] <= 390

        image_path = tmp_path / "square.png"
        image_path.write_bytes(PNG)
        page.set_input_files("#file-input", str(image_path))
        page.wait_for_selector("#attachment-tray .tray-item img")
        page.wait_for_function(
            "() => !document.querySelector('#attachment-tray .tray-item.uploading')")
        page.screenshot(path=str(shot_dir / "musehub-1.3.0-mobile-dark-preview.png"))

        page.fill("#composer-input", "這張圖請看一下")
        page.click("#btn-send")
        page.wait_for_selector(".bubble .att-image img")
        page.wait_for_function(
            "() => { const i = document.querySelector('.bubble .att-image img');"
            " return i && i.complete && i.naturalWidth > 0; }")
        page.screenshot(path=str(shot_dir / "musehub-1.3.0-mobile-dark-image.png"))
        page.click(".bubble .att-image")
        page.wait_for_selector("#lightbox:not(.hidden)")
        page.screenshot(path=str(shot_dir / "musehub-1.3.0-mobile-dark-lightbox.png"))
        page.click("#lightbox-close")

        page.emulate_media(color_scheme="light")
        page.wait_for_timeout(200)
        page.screenshot(path=str(shot_dir / "musehub-1.3.0-mobile-light-image.png"))

        if shot_dir != tmp_path:
            for name in ("musehub-1.3.0-mobile-dark-preview.png",
                         "musehub-1.3.0-mobile-dark-image.png",
                         "musehub-1.3.0-mobile-dark-lightbox.png",
                         "musehub-1.3.0-mobile-light-image.png"):
                assert (shot_dir / name).is_file()
    finally:
        context.close()
        browser.close()
        pw.stop()
