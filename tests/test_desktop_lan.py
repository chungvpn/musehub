"""桌面版的「開放區網連線」開關：.env 記憶、重新綁定、QR、首次密碼提示。"""

import io
import sys

import pytest
from fastapi.testclient import TestClient

import desktop_entry as entry
from app.config import Settings
from app.desktop import (
    DesktopController,
    LOOPBACK_HOST,
    LAN_HOST,
    ServerStartError,
    detect_lan_ip,
    lan_enabled,
    qr_png,
    qr_svg,
    update_env_file,
)
from app.main import _is_loopback, create_app

PASSWORD = "test-pin-1234"


# --------------------------------------------------------------------------- #
# .env 記憶
# --------------------------------------------------------------------------- #

def test_update_env_file_replaces_the_value_and_keeps_the_rest(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# 我自己寫的註解\nHUB_PASSWORD=abc\nHUB_LAN_ENABLED=0\nHUB_USER_NAME=小明\n",
        encoding="utf-8")

    assert update_env_file(env, {"HUB_LAN_ENABLED": "1"}) is True

    text = env.read_text(encoding="utf-8")
    assert "HUB_LAN_ENABLED=1" in text
    assert "HUB_LAN_ENABLED=0" not in text
    assert text.count("HUB_LAN_ENABLED=") == 1
    assert "# 我自己寫的註解" in text
    assert "HUB_PASSWORD=abc" in text and "HUB_USER_NAME=小明" in text


def test_update_env_file_appends_a_missing_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("HUB_PASSWORD=abc\n", encoding="utf-8")

    assert update_env_file(env, {"HUB_LAN_ENABLED": "1"}) is True

    assert "HUB_LAN_ENABLED=1" in env.read_text(encoding="utf-8").splitlines()


def test_update_env_file_creates_the_file(tmp_path):
    env = tmp_path / "new" / ".env"

    assert update_env_file(env, {"HUB_LAN_ENABLED": "0"}) is True

    assert env.read_text(encoding="utf-8").strip() == "HUB_LAN_ENABLED=0"


def test_update_env_file_reports_failure_for_an_unwritable_path(tmp_path):
    env = tmp_path / ".env"
    env.mkdir()  # a directory where a file is expected

    assert update_env_file(env, {"HUB_LAN_ENABLED": "1"}) is False


def test_lan_enabled_reads_the_flag_we_write(tmp_path):
    env = tmp_path / ".env"
    update_env_file(env, {"HUB_LAN_ENABLED": "1"})
    values = entry.load_env_file(env)

    assert lan_enabled(values) is True
    assert lan_enabled({"HUB_LAN_ENABLED": "0"}) is False
    assert lan_enabled({}) is False


# --------------------------------------------------------------------------- #
# 監聽位址切換
# --------------------------------------------------------------------------- #

class FakeServers:
    """Stands in for uvicorn: records what would have been bound."""

    def __init__(self, fail_hosts=()):
        self.starts: list[tuple[str, int]] = []
        self.stops: list[tuple[str, int]] = []
        self.fail_hosts = set(fail_hosts)

    def __call__(self, app_factory, host, port):
        return _FakeListener(self, app_factory, host, port)


class _FakeListener:
    def __init__(self, owner, app_factory, host, port):
        self.owner, self.app_factory, self.host, self.port = owner, app_factory, host, port

    def start(self, timeout=25.0):
        if self.host in self.owner.fail_hosts:
            raise ServerStartError(f"無法在 {self.host}:{self.port} 啟動（連接埠可能已被其他程式占用）")
        self.owner.starts.append((self.host, self.port))

    def stop(self, timeout=10.0):
        self.owner.stops.append((self.host, self.port))


def make_controller(tmp_path, servers, *, host=LOOPBACK_HOST, lan_ip="192.168.1.23"):
    env = tmp_path / ".env"
    env.write_text("HUB_PASSWORD=abc\nHUB_LAN_ENABLED=0\n", encoding="utf-8")
    return DesktopController(
        lambda: object(), host=host, port=8080, env_path=env,
        server_factory=servers, ip_resolver=lambda: lan_ip, switch_delay=0)


def test_desktop_starts_on_loopback_only(tmp_path):
    servers = FakeServers()
    controller = make_controller(tmp_path, servers)

    controller.start()
    status = controller.status()

    assert servers.starts == [(LOOPBACK_HOST, 8080)]
    assert status["lan_enabled"] is False
    assert status["lan_url"] == ""
    assert status["local_url"] == "http://127.0.0.1:8080"
    assert status["desktop"] is True


def test_switch_on_rebinds_persists_and_reports_the_phone_url(tmp_path):
    servers = FakeServers()
    controller = make_controller(tmp_path, servers)
    controller.start()

    first = controller.switch(True)
    assert first["switching"] is True and first["pending_lan_enabled"] is True
    assert controller.wait(5) is True

    status = controller.status()
    assert status["lan_enabled"] is True and status["host"] == LAN_HOST
    assert status["lan_url"] == "http://192.168.1.23:8080"
    assert servers.stops == [(LOOPBACK_HOST, 8080)]
    assert servers.starts == [(LOOPBACK_HOST, 8080), (LAN_HOST, 8080)]
    assert entry.load_env_file(controller.env_path)["HUB_LAN_ENABLED"] == "1"


def test_switch_off_goes_back_to_loopback_and_is_remembered(tmp_path):
    servers = FakeServers()
    controller = make_controller(tmp_path, servers, host=LAN_HOST)
    controller.start()

    controller.switch(False)
    controller.wait(5)

    assert controller.host == LOOPBACK_HOST
    assert entry.load_env_file(controller.env_path)["HUB_LAN_ENABLED"] == "0"


def test_switch_to_the_current_state_does_not_restart_the_server(tmp_path):
    servers = FakeServers()
    controller = make_controller(tmp_path, servers)
    controller.start()

    controller.switch(False)

    assert controller.switching is False
    assert servers.starts == [(LOOPBACK_HOST, 8080)]
    assert entry.load_env_file(controller.env_path)["HUB_LAN_ENABLED"] == "0"


def test_a_busy_port_keeps_the_old_listener_and_explains_why(tmp_path):
    servers = FakeServers(fail_hosts={LAN_HOST})
    controller = make_controller(tmp_path, servers)
    controller.start()

    controller.switch(True)
    controller.wait(5)

    status = controller.status()
    assert status["lan_enabled"] is False and status["host"] == LOOPBACK_HOST
    assert "連接埠" in status["error"]
    # the old socket is back: loopback twice (initial + rollback)
    assert servers.starts.count((LOOPBACK_HOST, 8080)) == 2
    assert entry.load_env_file(controller.env_path)["HUB_LAN_ENABLED"] == "0"


def test_second_switch_while_one_is_running_is_ignored(tmp_path):
    servers = FakeServers()
    env = tmp_path / ".env"
    controller = DesktopController(lambda: object(), port=8080, env_path=env,
                                   server_factory=servers, switch_delay=0.3,
                                   ip_resolver=lambda: "192.168.1.23")
    controller.start()

    controller.switch(True)
    again = controller.switch(False)
    controller.wait(5)

    assert again["switching"] is True
    assert controller.host == LAN_HOST  # the first request won
    assert servers.starts == [(LOOPBACK_HOST, 8080), (LAN_HOST, 8080)]


def test_no_lan_ip_means_no_phone_url(tmp_path):
    servers = FakeServers()
    controller = make_controller(tmp_path, servers, host=LAN_HOST, lan_ip="127.0.0.1")
    controller.start()

    status = controller.status()

    assert status["lan_enabled"] is True
    assert status["lan_url"] == ""


def test_controller_without_env_file_still_starts_and_switches(tmp_path):
    servers = FakeServers()
    controller = DesktopController(lambda: object(), port=8080,
                                   server_factory=servers, switch_delay=0,
                                   ip_resolver=lambda: "10.0.0.5")
    controller.start()
    controller.switch(True)
    controller.wait(5)

    assert controller.status()["lan_url"] == "http://10.0.0.5:8080"


def test_detect_lan_ip_uses_the_interface_the_os_would_use(monkeypatch):
    import app.desktop as desktop

    class _Sock:
        def settimeout(self, _v): pass
        def connect(self, _t): pass
        def getsockname(self): return ("192.168.1.23", 5555)
        def close(self): pass

    monkeypatch.setattr(desktop.socket, "socket", lambda *a, **k: _Sock())

    assert detect_lan_ip() == "192.168.1.23"


# --------------------------------------------------------------------------- #
# QR Code（本機產生）
# --------------------------------------------------------------------------- #

def test_qr_svg_is_a_standalone_svg():
    svg = qr_svg("http://192.168.1.23:8080")

    assert svg.startswith(b"<?xml") or svg.lstrip().startswith(b"<svg")
    assert b"<svg" in svg and b"path" in svg


def test_qr_png_is_a_png():
    png = qr_png("http://192.168.1.23:8080")

    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 200


def test_qr_svg_and_png_differ_for_different_urls():
    assert qr_svg("http://10.0.0.2:8080") != qr_svg("http://10.0.0.9:8080")


# --------------------------------------------------------------------------- #
# 只有本機 loopback 才看得到初始密碼
# --------------------------------------------------------------------------- #

class _Req:
    def __init__(self, host, headers=None):
        self.client = type("C", (), {"host": host})()
        self.headers = headers or {}


def test_is_loopback_accepts_local_addresses_only():
    assert _is_loopback(_Req("127.0.0.1")) is True
    assert _is_loopback(_Req("::1")) is True
    assert _is_loopback(_Req("::ffff:127.0.0.1")) is True
    assert _is_loopback(_Req("192.168.1.23")) is False
    assert _is_loopback(_Req("testclient")) is False


def test_is_loopback_ignores_a_forged_forwarded_header():
    forged = _Req("192.168.1.23", {"x-forwarded-for": "127.0.0.1"})
    assert _is_loopback(forged) is False


def test_is_loopback_refuses_to_guess_behind_a_trusted_proxy(monkeypatch):
    monkeypatch.setenv("HUB_TRUST_PROXY", "1")
    assert _is_loopback(_Req("127.0.0.1")) is False


def test_initial_password_is_shown_only_on_the_desktop_login_page(tmp_path):
    settings = Settings(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                        secret="unit-secret", user_name="使用者")

    local = create_app(settings, initial_password="K7QF-3M9P-XR2D-8TZW")
    with TestClient(local, client=("127.0.0.1", 50001)) as client:
        assert client.get("/api/login").json()["initial_password"] == "K7QF-3M9P-XR2D-8TZW"

    LAN = create_app(Settings(db_path=str(tmp_path / "hub2.db"), password=PASSWORD,
                              secret="unit-secret"))
    with TestClient(LAN, client=("192.168.1.23", 50002)) as client:
        assert client.get("/api/login").json()["initial_password"] == ""


def test_initial_password_disappears_after_the_user_changes_it(tmp_path):
    settings = Settings(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                        secret="unit-secret")
    app = create_app(settings, initial_password="K7QF-3M9P-XR2D-8TZW")
    with TestClient(app, client=("127.0.0.1", 50003)) as client:
        assert client.get("/api/login").json()["initial_password"]
        client.post("/api/login", json={"password": PASSWORD})
        client.headers.update({"X-MuseHub": "1"})
        r = client.post("/api/change-password", json={
            "current_password": PASSWORD, "new_password": "new-pin-9876",
            "confirm_password": "new-pin-9876"})
        assert r.status_code == 200, r.text
        assert client.get("/api/login").json()["initial_password"] == ""


def test_a_plain_online_deployment_never_offers_the_hint(tmp_path):
    settings = Settings(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                        secret="unit-secret")
    with TestClient(create_app(settings), client=("127.0.0.1", 50004)) as client:
        assert client.get("/api/login").json()["initial_password"] == ""


def test_initial_password_hint_requires_the_auto_generated_marker(tmp_path):
    env = tmp_path / ".env"
    env.write_text("HUB_PASSWORD=typed-by-hand\n", encoding="utf-8")
    assert entry.initial_password_hint(env, {}) == ""

    env.write_text("HUB_PASSWORD=K7QF-3M9P-XR2D-8TZW\nHUB_PASSWORD_AUTO=1\n",
                   encoding="utf-8")
    assert entry.initial_password_hint(env, {}) == "K7QF-3M9P-XR2D-8TZW"


# --------------------------------------------------------------------------- #
# /api/desktop/* 端點
# --------------------------------------------------------------------------- #

class StubController:
    def __init__(self):
        self.calls: list[bool] = []
        self.state = {"desktop": True, "lan_enabled": False, "host": LOOPBACK_HOST,
                      "port": 8080, "local_url": "http://127.0.0.1:8080",
                      "lan_url": "", "lan_ip": "", "switching": False,
                      "pending_lan_enabled": None, "error": ""}

    def status(self):
        return dict(self.state)

    def switch(self, enable):
        self.calls.append(bool(enable))
        self.state["switching"] = True
        self.state["pending_lan_enabled"] = bool(enable)
        return dict(self.state)

    def lan_url(self):
        return self.state["lan_url"]


@pytest.fixture()
def desktop_app(tmp_path):
    settings = Settings(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                        secret="unit-secret")
    controller = StubController()
    app = create_app(settings, desktop=controller)
    with TestClient(app) as client:
        yield client, controller


def _login(client):
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
    client.headers.update({"X-MuseHub": "1"})


def test_desktop_routes_need_a_session(desktop_app):
    client, _ = desktop_app
    assert client.get("/api/desktop/lan").status_code == 401
    assert client.post("/api/desktop/lan", json={"enabled": True}).status_code == 401


def test_lan_state_is_served_to_a_logged_in_desktop(desktop_app):
    client, _ = desktop_app
    _login(client)

    assert client.get("/api/me").json()["desktop"] is True
    body = client.get("/api/desktop/lan").json()
    assert body["lan_enabled"] is False and body["desktop"] is True


def test_toggling_needs_the_csrf_header(desktop_app):
    client, controller = desktop_app
    _login(client)

    r = client.post("/api/desktop/lan", json={"enabled": True},
                    headers={"X-MuseHub": ""})
    assert r.status_code == 403
    assert controller.calls == []


def test_toggling_calls_the_controller(desktop_app):
    client, controller = desktop_app
    _login(client)

    r = client.post("/api/desktop/lan", json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["switching"] is True
    assert controller.calls == [True]


def test_qr_endpoint_is_409_while_the_lan_is_closed(desktop_app):
    client, _ = desktop_app
    _login(client)

    assert client.get("/api/desktop/lan/qr.svg").status_code == 409
    assert client.get("/api/desktop/lan/qr.png").status_code == 409


def test_qr_svg_matches_the_open_lan_url(desktop_app):
    client, controller = desktop_app
    _login(client)
    controller.state.update(lan_enabled=True, host=LAN_HOST,
                            lan_url="http://192.168.1.23:8080",
                            lan_ip="192.168.1.23")

    r = client.get("/api/desktop/lan/qr.svg")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["cache-control"] == "no-store"
    assert b"<svg" in r.content


def test_qr_png_is_served_after_opening_the_lan(desktop_app):
    client, controller = desktop_app
    _login(client)
    controller.state.update(lan_enabled=True, host=LAN_HOST,
                            lan_url="http://192.168.1.23:8080")

    r = client.get("/api/desktop/lan/qr.png")

    assert r.status_code == 200
    assert r.content.startswith(b"\x89PNG")


def test_a_docker_style_app_has_no_desktop_surface(tmp_path):
    settings = Settings(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                        secret="unit-secret")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/login").json()["desktop"] is False
        assert client.get("/api/desktop/lan").status_code == 404


# --------------------------------------------------------------------------- #
# 沒有終端機（console=False）也要能跑
# --------------------------------------------------------------------------- #

def test_ensure_std_streams_keeps_a_real_stream(monkeypatch):
    fake = io.StringIO()
    monkeypatch.setattr(sys, "stdout", fake)

    entry._ensure_std_streams()

    assert sys.stdout is fake


def test_ensure_std_streams_uses_the_inherited_handle(monkeypatch):
    fake = io.StringIO()
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(entry, "_open_std_handle", lambda handle_id: fake)

    entry._ensure_std_streams()

    assert sys.stdout is fake
    print("banner", flush=True)
    assert "banner" in fake.getvalue()


def test_ensure_std_streams_falls_back_to_null_without_a_console(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(entry, "_open_std_handle", lambda handle_id: None)

    entry._ensure_std_streams()

    assert sys.stdout is not None and sys.stderr is not None
    print("不應該爆掉")     # must not raise AttributeError
    assert sys.stdout.isatty() is False


def test_print_survives_a_missing_stdout(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)

    entry._print("MuseHub 已啟動")   # no exception, nothing to print to


def test_print_survives_an_unknown_encoding(monkeypatch):
    class _AsciiOnly:
        def write(self, text):
            text.encode("ascii")

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdout", _AsciiOnly())

    entry._print("MuseHub 已啟動 http://127.0.0.1:8080")


# --------------------------------------------------------------------------- #
# 視窗 / 系統匣的相依（Windows 專屬，裝不起來 CI 就會紅）
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 版需要 pywebview")
def test_window_and_tray_packages_are_installed():
    import pystray  # noqa: F401
    import webview

    assert hasattr(webview, "create_window") and hasattr(webview, "start")
    assert hasattr(pystray, "Icon") and hasattr(pystray, "Menu")


def test_webview2_check_is_false_off_windows():
    if sys.platform == "win32":
        pytest.skip("Windows 上由實機決定")
    assert entry.webview2_available() is False


def test_tray_icon_is_built_from_the_packaged_icon():
    image = entry._tray_image()
    if image is None:
        pytest.skip("這個環境沒有 Pillow")
    assert image.size == (64, 64)


def test_browser_candidates_only_lists_existing_files(monkeypatch, tmp_path):
    exe = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("ProgramW6432", raising=False)

    assert entry._browser_candidates() == [exe]


def test_run_window_falls_back_when_webview2_is_missing(monkeypatch):
    called = {}

    monkeypatch.setattr(entry, "webview2_available", lambda: False)
    monkeypatch.setattr(entry, "_run_browser_window",
                        lambda controller, *, url, data_dir: called.setdefault("url", url) and 0)

    code = entry._run_window(object(), url="http://127.0.0.1:8080", data_dir=object())

    assert code == 0
    assert called["url"] == "http://127.0.0.1:8080"
