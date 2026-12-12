"""Desktop entry (MuseHub.exe): zero-config .env, LAN URL, QR, ports, frozen paths."""

import socket
import sys

import pytest

import desktop_entry as entry
from app import paths


# --------------------------------------------------------------------------- #
# .env parsing / generation
# --------------------------------------------------------------------------- #

def test_parse_env_text_handles_comments_quotes_and_export():
    text = """\
# comment
HUB_PASSWORD="a b c"
export HUB_USER_NAME='小明'
HUB_PORT=8080
EMPTY=
no_equals_here
"""
    assert entry.parse_env_text(text) == {
        "HUB_PASSWORD": "a b c",
        "HUB_USER_NAME": "小明",
        "HUB_PORT": "8080",
        "EMPTY": "",
    }


def test_bootstrap_env_creates_only_the_secret_and_writes_it(tmp_path):
    env_path = tmp_path / ".env"
    environ: dict[str, str] = {}

    generated = entry.bootstrap_env(env_path, environ, write=True)

    # 預設沒有登入密碼：只產生持久化的加密金鑰
    assert set(generated) == {"HUB_SECRET"}
    assert len(generated["HUB_SECRET"]) == 64
    assert environ["HUB_SECRET"] == generated["HUB_SECRET"]
    assert "HUB_PASSWORD" not in environ
    written = entry.load_env_file(env_path)
    assert written["HUB_SECRET"] == generated["HUB_SECRET"]
    assert "HUB_PASSWORD" not in written
    text = env_path.read_text(encoding="utf-8")
    assert "# HUB_PASSWORD=" in text, "範例留成註解，才知道可以在 .env 自己填"


def test_bootstrap_env_keeps_a_password_the_user_typed(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("HUB_PASSWORD=my-own-password\nHUB_SECRET=s\n", encoding="utf-8")

    assert entry.bootstrap_env(env_path, {}) == {}
    assert entry.load_env_file(env_path)["HUB_PASSWORD"] == "my-own-password"


def test_a_v140_auto_password_is_retired_on_upgrade(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# 我自己寫的註解\nHUB_SECRET=abc123\n"
        "HUB_PASSWORD=K7QF-3M9P-XR2D-8TZW\nHUB_PASSWORD_AUTO=1\n",
        encoding="utf-8")
    environ: dict[str, str] = {}

    generated = entry.bootstrap_env(env_path, environ)

    assert generated == {}
    assert "HUB_PASSWORD" not in environ, "舊版自動產生的密碼不該再拿來登入"
    text = env_path.read_text(encoding="utf-8")
    assert "# HUB_PASSWORD=" in text
    assert "\nHUB_PASSWORD=K7QF" not in text
    assert "HUB_PASSWORD_AUTO" not in text
    assert "HUB_SECRET=abc123" in text and "# 我自己寫的註解" in text


def test_the_auto_password_stays_when_the_secret_was_never_saved(tmp_path):
    """No HUB_SECRET means the encryption key is derived from the password."""
    env_path = tmp_path / ".env"
    env_path.write_text("HUB_PASSWORD=K7QF-3M9P-XR2D-8TZW\nHUB_PASSWORD_AUTO=1\n",
                        encoding="utf-8")
    environ: dict[str, str] = {}

    entry.bootstrap_env(env_path, environ)

    assert environ["HUB_PASSWORD"] == "K7QF-3M9P-XR2D-8TZW"
    assert environ["HUB_SECRET"]


def test_a_password_from_the_shell_is_never_retired(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("HUB_SECRET=s\nHUB_PASSWORD=K7QF-3M9P-XR2D-8TZW\nHUB_PASSWORD_AUTO=1\n",
                        encoding="utf-8")
    environ = {"HUB_PASSWORD": "K7QF-3M9P-XR2D-8TZW"}

    entry.bootstrap_env(env_path, environ)

    assert environ["HUB_PASSWORD"] == "K7QF-3M9P-XR2D-8TZW"


def test_looks_auto_generated_matches_only_the_old_pattern():
    assert entry.looks_auto_generated("K7QF-3M9P-XR2D-8TZW")
    assert not entry.looks_auto_generated("my-own-password")
    assert not entry.looks_auto_generated("K7QF-3M9P-XR2D")
    assert not entry.looks_auto_generated("K7QF-3M9P-XR2D-8TZ0")  # 0 not in alphabet
    assert not entry.looks_auto_generated("")


def test_bootstrap_env_is_stable_on_second_start(tmp_path):
    env_path = tmp_path / ".env"
    first = entry.bootstrap_env(env_path, {})
    second = entry.bootstrap_env(env_path, {})

    assert second == {}
    assert entry.load_env_file(env_path)["HUB_SECRET"] == first["HUB_SECRET"]
    assert "HUB_PASSWORD" not in entry.load_env_file(env_path)


def test_bootstrap_env_prefers_real_environment_over_file(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("HUB_PASSWORD=from-file\nHUB_SECRET=file-secret\n", encoding="utf-8")
    environ = {"HUB_PASSWORD": "from-shell"}

    generated = entry.bootstrap_env(env_path, environ, write=False)

    assert generated == {}
    assert environ["HUB_PASSWORD"] == "from-shell"
    assert environ["HUB_SECRET"] == "file-secret"


def test_bootstrap_env_keeps_user_comments_when_appending(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("# 我自己寫的註解\nHUB_USER_NAME=小明\n", encoding="utf-8")

    entry.bootstrap_env(env_path, {})

    text = env_path.read_text(encoding="utf-8")
    assert "# 我自己寫的註解" in text
    assert "HUB_USER_NAME=小明" in text
    assert "HUB_SECRET=" in text


def test_bootstrap_env_survives_read_only_environment_write(tmp_path, monkeypatch):
    env_path = tmp_path / "ro" / ".env"

    def boom(*_args, **_kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(entry, "write_env_file", boom)
    generated = entry.bootstrap_env(env_path, {})

    assert "HUB_SECRET" in generated
    assert generated.get("_write_failed") == "1"


# --------------------------------------------------------------------------- #
# LAN IP / QR
# --------------------------------------------------------------------------- #

class _FakeSocket:
    def __init__(self, ip="192.168.1.23", fail=False):
        self.ip = ip
        self.fail = fail
        self.closed = False

    def settimeout(self, _value):
        pass

    def connect(self, _target):
        if self.fail:
            raise OSError("network is unreachable")

    def getsockname(self):
        return (self.ip, 5555)

    def close(self):
        self.closed = True


def test_detect_lan_ip_uses_the_interface_the_os_would_use(monkeypatch):
    import app.desktop as desktop

    fake = _FakeSocket("192.168.1.23")
    monkeypatch.setattr(desktop.socket, "socket", lambda *a, **k: fake)

    assert entry.detect_lan_ip() == "192.168.1.23"
    assert fake.closed is True


def test_detect_lan_ip_falls_back_to_hostname(monkeypatch):
    import app.desktop as desktop

    monkeypatch.setattr(desktop.socket, "socket",
                        lambda *a, **k: _FakeSocket(fail=True))
    monkeypatch.setattr(desktop.socket, "gethostbyname_ex",
                        lambda _host: ("pc", [], ["169.254.3.4", "10.0.0.7"]))

    assert entry.detect_lan_ip() == "10.0.0.7"


def test_detect_lan_ip_returns_loopback_when_offline(monkeypatch):
    import app.desktop as desktop

    monkeypatch.setattr(desktop.socket, "socket",
                        lambda *a, **k: _FakeSocket(fail=True))
    monkeypatch.setattr(desktop.socket, "gethostbyname_ex",
                        lambda _host: ("pc", [], ["127.0.0.1"]))

    assert entry.detect_lan_ip() == "127.0.0.1"


def test_qr_lines_is_a_square_half_block_code():
    lines = entry.qr_lines("http://192.168.1.23:8080")
    assert lines, "qrcode is a dependency, the QR must render"
    width = len(lines[0])
    assert all(len(line) == width for line in lines)
    # half blocks double the rows, so height is about half the module count
    assert 10 <= len(lines) <= 60
    assert any("█" in line or "▀" in line or "▄" in line for line in lines)


def test_qr_lines_returns_nothing_without_the_optional_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "qrcode", None)
    assert entry.qr_lines("http://127.0.0.1:8080") == []


# --------------------------------------------------------------------------- #
# banner / port
# --------------------------------------------------------------------------- #

def test_banner_shows_both_urls_password_state_firewall_and_qr(tmp_path):
    banner = entry.startup_banner(
        version="1.4.1", local_url="http://127.0.0.1:8080",
        lan_url="http://192.168.1.23:8080", data_dir=tmp_path,
        password_enabled=False)

    assert "http://127.0.0.1:8080" in banner
    assert "http://192.168.1.23:8080" in banner
    assert "登入密碼" in banner
    assert "未設定" in banner and "免密碼" in banner
    assert "同一個 Wi-Fi" in banner
    assert "防火牆" in banner and "私人網路" in banner
    assert "█" in banner or "▀" in banner or "▄" in banner


def test_banner_says_when_a_password_is_set(tmp_path):
    banner = entry.startup_banner(
        version="1.4.1", local_url="http://127.0.0.1:8080",
        lan_url="http://127.0.0.1:8080", data_dir=tmp_path,
        password_enabled=True)

    assert "沒有偵測到區網 IP" in banner
    assert "登入密碼" in banner and "已設定" in banner
    assert "未設定" not in banner


def test_banner_for_a_local_only_server_says_so_and_shows_no_qr(tmp_path):
    banner = entry.startup_banner(
        version="1.4.1", local_url="http://127.0.0.1:8080",
        lan_url="http://127.0.0.1:8080", data_dir=tmp_path,
        password_enabled=True, local_only=True)

    assert "未開放" in banner
    assert "手機區網連線" in banner
    assert "█" not in banner and "▀" not in banner


def test_banner_never_prints_a_password(tmp_path):
    banner = entry.startup_banner(
        version="1.4.1", local_url="http://127.0.0.1:8080",
        lan_url="http://127.0.0.1:8080", data_dir=tmp_path,
        password_enabled=True, local_only=True)

    # 密碼只在資料庫（雜湊）與 .env 裡的面版上，啟動 banner 不印任何長相像密碼的字串
    assert "K7QF" not in banner
    assert "登入密碼" in banner


def test_resolve_host_prefers_the_explicit_flags_and_then_the_saved_switch():
    assert entry.resolve_host("10.1.2.3", {}) == "10.1.2.3"
    assert entry.resolve_host("", {"HUB_HOST": "0.0.0.0"}) == "0.0.0.0"
    assert entry.resolve_host("", {"HUB_LAN_ENABLED": "1"}) == entry.LAN_HOST
    assert entry.resolve_host("", {"HUB_LAN_ENABLED": "0"}) == entry.LOOPBACK_HOST
    assert entry.resolve_host("", {}) == entry.LOOPBACK_HOST


def test_resolve_port_precedence():
    assert entry.resolve_port(9090, {}) == 9090
    assert entry.resolve_port(0, {"HUB_PORT": "8081"}) == 8081
    assert entry.resolve_port(0, {"PORT": "9000"}) == 9000
    assert entry.resolve_port(0, {"HUB_PORT": "abc"}) == entry.DEFAULT_PORT
    assert entry.resolve_port(0, {}) == entry.DEFAULT_PORT


def test_port_in_use_detects_a_listening_socket():
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        assert entry.port_in_use("127.0.0.1", port) is True
    finally:
        holder.close()
    assert entry.port_in_use("127.0.0.1", port) is False


# --------------------------------------------------------------------------- #
# frozen (.exe) layout
# --------------------------------------------------------------------------- #

def test_paths_from_source_point_at_the_checkout():
    assert paths.is_frozen() is False
    assert paths.static_dir() == (paths.bundle_root() / "app" / "static")
    assert (paths.static_dir() / "index.html").is_file()


def test_paths_in_a_frozen_build_use_meipass_and_the_exe_folder(tmp_path, monkeypatch):
    meipass = tmp_path / "_MEI12345"
    (meipass / "app" / "static").mkdir(parents=True)
    (meipass / "app" / "static" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    exe_dir = tmp_path / "MuseHub-win64"
    exe_dir.mkdir()
    exe = exe_dir / "MuseHub.exe"
    exe.write_bytes(b"MZ")

    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(exe), raising=False)
    monkeypatch.delenv("HUB_DATA_DIR", raising=False)
    monkeypatch.delenv("HUB_ENV_FILE", raising=False)

    assert paths.is_frozen() is True
    assert paths.bundle_root() == meipass
    assert paths.static_dir() == meipass / "app" / "static"
    assert (paths.static_dir() / "index.html").is_file()
    assert paths.executable_dir() == exe_dir
    assert paths.data_dir() == exe_dir / "data"
    assert paths.default_db_path() == exe_dir / "data" / "musehub.db"
    assert paths.env_file() == exe_dir / ".env"


def test_paths_honour_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATA_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("HUB_ENV_FILE", str(tmp_path / "custom.env"))

    assert paths.data_dir() == tmp_path / "elsewhere"
    assert paths.default_db_path() == tmp_path / "elsewhere" / "musehub.db"
    assert paths.env_file() == tmp_path / "custom.env"


def test_frozen_settings_default_database_lives_next_to_the_exe(tmp_path, monkeypatch):
    from app.config import Settings

    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(tmp_path / "MuseHub.exe"), raising=False)
    monkeypatch.delenv("MUSEHUB_DB", raising=False)
    monkeypatch.delenv("HUB_DB_PATH", raising=False)
    monkeypatch.setenv("HUB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HUB_PASSWORD", "pw-for-test")

    settings = Settings.from_env()

    assert settings.db_path == str(tmp_path / "data" / "musehub.db")
    assert (tmp_path / "data").is_dir()
