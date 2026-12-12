"""MuseHub 桌面啟動入口 — 雙擊即用的獨立視窗版。

`MuseHub.exe`（PyInstaller）與 `python desktop_entry.py` 都走這裡：

1. 把 `data/`（資料庫、上傳檔、`musehub.log`）與 `.env` 放在「執行檔旁邊」，
   不是程式碼目錄，也不是 %TEMP%，所以重開、換版本、整包複製到另一台電腦，
   資料都還在。
2. 第一次啟動若沒有 `.env`，只自動產生一組持久的 `HUB_SECRET` 寫進 `.env`。
   **預設沒有登入密碼**：開啟就直接進入主畫面，要保護時在「設定 → 🔑 登入密碼」
   自己設定（存在資料庫，不寫在 `.env`）。v1.4.0 自動產生的那組密碼會在啟動時
   自動停用（見 `disable_auto_password`）。
3. 桌面版預設只監聽 `127.0.0.1:8080`。要讓同一個 Wi-Fi 的手機連，
   在網頁「設定 → 手機區網連線」打開開關（會寫回 `.env` 的 `HUB_LAN_ENABLED`）。
4. 前景是 `pywebview`（Windows 內建 Edge WebView2）的獨立視窗，沒有網址列；
   按視窗右上角 X 會縮到系統匣，背景伺服器、Muse 連線與手機連線都不會斷。
5. `HUB_NO_BROWSER=1`（或 `--no-browser`）＝無頭模式：不開任何視窗，
   把啟動資訊（含「已啟動」、網址與登入密碼狀態）印到 stdout 後直接跑伺服器，
   供 GitHub Actions 的 smoke test 與自動化使用。
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import Mapping, MutableMapping

from app import paths
from app.desktop import (
    DEFAULT_PORT,
    LAN_HOST,
    LOOPBACK_HOST,
    DesktopController,
    detect_lan_ip,
    is_loopback,
    lan_enabled,
    truthy,
)

# desktop_entry builds the FastAPI app itself with the settings it just
# bootstrapped; stop app.main from also creating one at import time with the
# default (Linux/Docker) paths. Must happen before app.main is imported.
os.environ.setdefault("MUSEHUB_NO_AUTOAPP", "1")

APP_TITLE = "MuseHub"
PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
AUTO_PASSWORD_KEY = "HUB_PASSWORD_AUTO"

_ENV_HEADER = """\
# MuseHub 設定檔（MuseHub.exe 第一次啟動時自動建立）
# 這個檔案和執行檔放在一起；整個資料夾（MuseHub.exe + data/ + .env）就是你的備份。
# 改完存檔後重新啟動 MuseHub.exe 即生效。

# 登入密碼：預設「不設定」，開啟 MuseHub 就直接進入主畫面。
# 要保護這個服務（例如開放區網給手機連）時，在視窗「設定 → 🔑 登入密碼」設定即可，
# 密碼會以雜湊存進 data/musehub.db，不必寫在這裡。
# 想改用固定密碼，也可以取消下面這行的註解再填：
# HUB_PASSWORD=
"""

_LOG_PATH: Path | None = None
_LOG_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# 密碼 / 隨機金鑰
# --------------------------------------------------------------------------- #

def looks_auto_generated(password: str) -> bool:
    """Is this one of the passwords v1.4.0 used to write into ``.env``?

    The format is ``K7QF-3M9P-XR2D-8TZW``: four groups of four from a
    mistype-friendly alphabet. A password the user typed never looks like this
    by accident, so it is safe to retire only those.
    """
    groups = (password or "").split("-")
    return len(groups) == 4 and all(
        len(group) == 4 and all(ch in PASSWORD_ALPHABET for ch in group)
        for group in groups)


# --------------------------------------------------------------------------- #
# .env：自己解析，不為了 24 行檔案多打包一個相依套件
# --------------------------------------------------------------------------- #

def parse_env_text(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; ``#`` comments, blank lines and ``export`` are ignored."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def load_env_file(path: Path) -> dict[str, str]:
    try:
        return parse_env_text(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        return {}


def write_env_file(path: Path, values: Mapping[str, str]) -> None:
    """Create or append ``.env`` while keeping whatever the user already wrote."""
    try:
        existing_text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        existing_text = ""
    except (OSError, UnicodeDecodeError):
        existing_text = ""
    if not existing_text.strip():
        body = _ENV_HEADER + "\n" + "".join(f"{k}={v}\n" for k, v in values.items())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return
    known = parse_env_text(existing_text)
    missing = {k: v for k, v in values.items() if not known.get(k)}
    if not missing:
        return
    addition = "\n# 以下由 MuseHub 自動補上（第一次啟動）\n"
    addition += "".join(f"{k}={v}\n" for k, v in missing.items())
    if not existing_text.endswith("\n"):
        addition = "\n" + addition
    with path.open("a", encoding="utf-8") as handle:
        handle.write(addition)


def bootstrap_env(env_path: Path,
                  environ: MutableMapping[str, str] | None = None,
                  *,
                  write: bool = True) -> dict[str, str]:
    """Make the app runnable with zero setup; returns the values it generated.

    Only ``HUB_SECRET`` is generated. There is no login password by default:
    the app opens straight into the main screen until the user sets one from
    the settings page. A leftover auto-generated ``HUB_PASSWORD`` from v1.4.0
    is retired here (commented out of ``.env``) so an upgrade does not keep
    asking for a password nobody chose.

    Precedence: real environment variables > ``.env`` > freshly generated.
    Existing ``.env`` values are copied into ``environ`` with ``setdefault`` so
    a value the user exported for this run still wins.
    """
    environ = os.environ if environ is None else environ
    existing = load_env_file(env_path)
    from_shell = {key for key in ("HUB_PASSWORD", "HUB_SECRET")
                  if (environ.get(key) or "").strip()}
    for key, value in existing.items():
        environ.setdefault(key, value)

    if (write and "HUB_PASSWORD" not in from_shell
            and truthy(existing.get(AUTO_PASSWORD_KEY))):
        candidate = (environ.get("HUB_PASSWORD") or "").strip()
        # Only when the secret is already persisted: without it the encryption
        # key is derived from the password, and changing that would make the
        # stored Muse cookies unreadable.
        if (looks_auto_generated(candidate)
                and (environ.get("HUB_SECRET") or "").strip()
                and disable_auto_password(env_path)):
            environ.pop("HUB_PASSWORD", None)
            environ.pop(AUTO_PASSWORD_KEY, None)

    generated: dict[str, str] = {}
    if not (environ.get("HUB_SECRET") or "").strip():
        generated["HUB_SECRET"] = secrets.token_hex(32)
    for key, value in generated.items():
        environ[key] = value

    if generated and write:
        try:
            write_env_file(env_path, {**existing, **generated})
        except OSError:
            # Read-only folder (e.g. Program Files): still starts, just not
            # remembered.
            generated.setdefault("_write_failed", "1")
    return generated


def disable_auto_password(env_path: Path) -> bool:
    """Comment out the password v1.4.0 generated instead of asking the user.

    Returns ``True`` when the file was rewritten. Comments, ordering and every
    other value stay exactly as the user wrote them; the ``HUB_PASSWORD_AUTO``
    marker line is dropped because it no longer means anything.
    """
    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False
    out: list[str] = []
    changed = False
    for raw in text.splitlines():
        key = _env_line_key(raw)
        if key == AUTO_PASSWORD_KEY:
            changed = True
            continue
        if key == "HUB_PASSWORD":
            out.append("# HUB_PASSWORD=（v1.4.1 起預設免密碼；這組舊版自動產生的密碼已停用）")
            changed = True
            continue
        out.append(raw)
    if not changed:
        return False
    try:
        env_path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def _env_line_key(line: str) -> str:
    """The ``KEY`` of a ``KEY=VALUE`` line, or ``""`` for comments and blanks."""
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return ""
    key = stripped.split("=", 1)[0].strip()
    if key.lower().startswith("export "):
        key = key[7:].strip()
    return key


def password_configured(settings) -> bool:
    """Does this install already require a login password?

    ``HUB_PASSWORD`` in the environment/``.env`` counts, and so does a hash the
    user set from the settings page (it lives in the database). Used for the
    startup banner, which is printed before the app's own state is reachable.
    """
    if (getattr(settings, "password", "") or "").strip():
        return True
    try:
        from app.db import Database
        from app.security import PASSWORD_HASH_KEY

        db = Database(settings.db_path)
        try:
            return bool(db.get_kv(PASSWORD_HASH_KEY))
        finally:
            db.close()
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 終端機 QR（無頭模式用；圖形版由網頁直接顯示 QR 圖）
# --------------------------------------------------------------------------- #

def qr_lines(text: str, *, border: int = 2) -> list[str]:
    """Terminal QR code using half blocks (one character per module).

    Two module rows share one text row via ▀▄█, so the code stays square on a
    normal terminal font. Returns ``[]`` when the optional ``qrcode`` package
    is not installed — the caller then just prints the URL.
    """
    try:
        import qrcode
    except Exception:
        return []
    try:
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=border)
        qr.add_data(text)
        qr.make(fit=True)
        matrix = [[bool(cell) for cell in row] for row in qr.get_matrix()]
    except Exception:
        return []
    if not matrix:
        return []
    width = len(matrix[0])
    blank = [False] * width
    lines: list[str] = []
    for y in range(0, len(matrix), 2):
        top = matrix[y]
        bottom = matrix[y + 1] if y + 1 < len(matrix) else blank
        lines.append("".join(
            "█" if t and b else "▀" if t else "▄" if b else " "
            for t, b in zip(top, bottom)))
    return lines


# --------------------------------------------------------------------------- #
# 沒有終端機時的輸出（console=False 的 exe）
# --------------------------------------------------------------------------- #

class _NullStream:
    """Stand-in for ``sys.stdout`` when a windowed build has no console."""

    encoding = "utf-8"
    errors = "replace"

    def write(self, text: str) -> int:
        return len(text or "")

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    def reconfigure(self, **_kwargs) -> None:
        pass


def _open_std_handle(handle_id: int):
    """Wrap an inherited Windows std handle as a text stream (or ``None``).

    A double-clicked GUI process has no console and CPython leaves
    ``sys.stdout`` as ``None``, so ``print`` would raise ``AttributeError``.
    When a parent redirected the output — which is what the Windows smoke test
    does with ``Start-Process -RedirectStandardOutput`` — the handle is valid,
    and reopening it keeps the startup banner in the file the test reads.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetStdHandle.argtypes = [ctypes.c_uint32]
        raw = kernel32.GetStdHandle(ctypes.c_uint32(handle_id & 0xFFFFFFFF))
        if not raw or raw == 2 ** 64 - 1:
            return None
        fd = msvcrt.open_osfhandle(raw, os.O_WRONLY)
        return os.fdopen(fd, "w", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        return None


def _ensure_std_streams() -> None:
    """Give ``sys.stdout``/``sys.stderr`` a destination even without a console."""
    for name, handle_id in (("stdout", -11), ("stderr", -12)):
        if getattr(sys, name, None) is not None:
            continue
        setattr(sys, name, _open_std_handle(handle_id) or _NullStream())


def _attach_parent_console() -> bool:
    """Borrow the terminal we were started from; a GUI build has no console.

    Called for ``--version`` / ``--help`` only: without it those flags would
    answer into nothing when typed in cmd.exe or PowerShell.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AttachConsole.argtypes = [ctypes.c_uint32]
        kernel32.AttachConsole.restype = ctypes.c_int
        # ATTACH_PARENT_PROCESS; fails (harmlessly) when double-clicked.
        if not kernel32.AttachConsole(ctypes.c_uint32(0xFFFFFFFF)):
            return False
        for name, handle_id in (("stdout", -11), ("stderr", -12), ("stdin", -10)):
            stream = _open_std_handle(handle_id)
            if stream is not None:
                setattr(sys, name, stream)
        # Keep the console's own encoding (cmd may be cp950) but never fail on a
        # character it cannot draw.
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.reconfigure(errors="replace")
        return True
    except Exception:
        return False


def setup_log_file(data_dir: Path) -> Path | None:
    """Mirror everything the exe prints into ``data/musehub.log``."""
    global _LOG_PATH
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        path = data_dir / "musehub.log"
        with contextlib.suppress(OSError):
            if path.exists() and path.stat().st_size > 2_000_000:
                path.replace(path.with_name("musehub.log.old"))
        _LOG_PATH = path
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger()
        if not any(isinstance(h, logging.FileHandler) for h in root.handlers):
            root.addHandler(handler)
        root.setLevel(logging.INFO)
        return path
    except OSError:
        _LOG_PATH = None
        return None


def _log(text: str) -> None:
    if _LOG_PATH is None:
        return
    try:
        with _LOG_LOCK, _LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def _emit(text: str) -> bool:
    """Write one line to ``sys.stdout``; ``False`` if that is not possible."""
    stream = sys.stdout
    if stream is None:
        return False
    try:
        stream.write(text + "\n")
        stream.flush()
        return True
    except UnicodeEncodeError:
        # Very old console without UTF-8: drop the box drawing, keep the URLs.
        try:
            stream.write(text.encode("ascii", "replace").decode("ascii") + "\n")
            stream.flush()
            return True
        except Exception:
            return False
    except Exception:
        return False


def _print(text: str) -> None:
    """Print to whatever stdout is (console, redirected file or nothing).

    Never raises: a windowed build can have no stdout at all, and the Windows
    smoke test reads a redirected file whose handle we may have to reopen.
    """
    _log(text)
    if _emit(text):
        return
    reopened = _open_std_handle(-11)
    if reopened is None:
        return
    sys.stdout = reopened
    _emit(text)


def _message_box(text: str, *, title: str = APP_TITLE, error: bool = False) -> None:
    """Tell the user something when there is no console to print to."""
    if os.name != "nt":
        return
    try:
        import ctypes

        flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, str(text), title, flags)
    except Exception:
        pass


def _pause(message: str) -> None:
    try:
        input(message)
    except (EOFError, KeyboardInterrupt, OSError, AttributeError):
        pass


def _report_and_hold(message: str, *, error: bool = True) -> None:
    """Show a startup problem: console build keeps a window, exe gets a dialog."""
    _print(message)
    if not paths.is_frozen():
        return
    if _stdout_looks_interactive():
        _pause("按 Enter 結束…")
        return
    _message_box(message, error=error)


def _stdout_looks_interactive() -> bool:
    try:
        return bool(sys.stdout and sys.stdout.isatty())
    except Exception:
        return False


def enable_utf8_console() -> None:
    """Let cmd.exe print 中文 and the QR half-blocks."""
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 啟動 banner
# --------------------------------------------------------------------------- #

def startup_banner(*, version: str, local_url: str, lan_url: str, data_dir: Path,
                   password_enabled: bool, show_qr: bool = True,
                   local_only: bool = False) -> str:
    """The block printed once the server is about to listen."""
    rule = "=" * 62
    thin = "-" * 62
    out: list[str] = [rule, f"  {APP_TITLE} {version}  已啟動（Windows 版）", thin,
                      f"  本機開啟：  {local_url}"]
    if local_only:
        out.append("  手機開啟：  未開放（目前只監聽本機）")
        out.append("              要用手機連：網頁「設定 → 手機區網連線」打開開關")
    else:
        out.append(f"  手機開啟：  {lan_url}")
        if is_loopback(lan_url.split("//")[-1].split(":")[0]):
            out.append("              （沒有偵測到區網 IP，請確認這台電腦已連上 Wi-Fi／網路線）")
        else:
            out.append("              （手機連同一個 Wi-Fi，或直接掃下面的 QR Code）")
    out.append(f"  資料位置：  {data_dir}")

    if password_enabled:
        out.append("  登入密碼：  已設定（要修改：視窗「設定 → 🔑 登入密碼」）")
    else:
        out.append("  登入密碼：  未設定（免密碼直接進入，可在「設定 → 🔑 登入密碼」設定）")

    lines = qr_lines(lan_url) if (show_qr and not local_only) else []
    if lines:
        out.append("")
        out.append("  用手機相機掃這個 QR Code：")
        out.extend("  " + line for line in lines)
        out.append("")
    out.extend([
        thin,
        "  ※ 第一次開啟若跳出「Windows 防火牆」通知，請勾選「私人網路」再按",
        "     「允許存取」，手機才連得到；公用網路不要勾。",
        "  ※ 要停止 MuseHub：系統匣圖示右鍵 →「結束 MuseHub」。",
        rule,
    ])
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 連線埠 / 位址
# --------------------------------------------------------------------------- #

def _env_flag(name: str) -> bool:
    return truthy(os.getenv(name) or "")


def port_in_use(host: str, port: int) -> bool:
    """Best-effort check so a busy port gives a readable message, not a traceback."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("0.0.0.0" if host in ("", "::") else host, port))
        return False
    except OSError:
        return True
    finally:
        probe.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_TITLE,
        description="MuseHub 桌面版：獨立視窗，手機可透過同一個 Wi-Fi 連線。")
    parser.add_argument("--host", default="", help="監聽位址（預設 127.0.0.1；"
                                                   f"要開放區網可設 {LAN_HOST}）")
    parser.add_argument("--port", type=int, default=0, help=f"連接埠（預設 {DEFAULT_PORT}）")
    parser.add_argument("--data-dir", default="", help="資料夾（資料庫、上傳檔、.env 所在）")
    parser.add_argument("--no-browser", action="store_true",
                        help="不開視窗，只在這個終端機跑伺服器（等同 HUB_NO_BROWSER=1）")
    parser.add_argument("--version", action="store_true", help="只印出版本後結束")
    return parser


def resolve_port(args_port: int, environ: Mapping[str, str] | None = None) -> int:
    environ = os.environ if environ is None else environ
    if args_port:
        return args_port
    for name in ("HUB_PORT", "PORT"):
        raw = (environ.get(name) or "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                continue
    return DEFAULT_PORT


def resolve_host(args_host: str, environ: Mapping[str, str] | None = None) -> str:
    """``--host`` > ``HUB_HOST`` > ``HUB_LAN_ENABLED`` > 只聽本機."""
    environ = os.environ if environ is None else environ
    explicit = (args_host or "").strip()
    if explicit:
        return explicit
    env_host = (environ.get("HUB_HOST") or "").strip()
    if env_host:
        return env_host
    return LAN_HOST if lan_enabled(environ) else LOOPBACK_HOST


# --------------------------------------------------------------------------- #
# 瀏覽器退階（沒有 WebView2 時的獨立視窗）
# --------------------------------------------------------------------------- #

def _browser_candidates() -> list[Path]:
    """Edge first (every Windows 10/11 has it), then Chrome."""
    bases = [os.getenv("ProgramFiles(x86)"), os.getenv("ProgramFiles"),
             os.getenv("LOCALAPPDATA"), os.getenv("ProgramW6432")]
    names = [
        ("Microsoft", "Edge", "Application", "msedge.exe"),
        ("Google", "Chrome", "Application", "chrome.exe"),
    ]
    found: list[Path] = []
    for base in bases:
        if not base:
            continue
        for parts in names:
            path = Path(base).joinpath(*parts)
            if path.is_file() and path not in found:
                found.append(path)
    return found


def _open_app_window(url: str, profile_dir: Path | None = None) -> bool:
    """Open an ``--app=`` window (no address bar) in Edge or Chrome."""
    for exe in _browser_candidates():
        args = [str(exe), f"--app={url}", "--window-size=1280,880"]
        if profile_dir is not None:
            with contextlib.suppress(OSError):
                profile_dir.mkdir(parents=True, exist_ok=True)
            args.append(f"--user-data-dir={profile_dir}")
        try:
            subprocess.Popen(args, close_fds=True)
            _log(f"以獨立視窗開啟：{exe}")
            return True
        except OSError as exc:
            _log(f"無法啟動 {exe}：{exc}")
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


def webview2_available() -> bool:
    """Is the Edge WebView2 runtime installed? (mshtml/IE would break the UI.)"""
    if os.name != "nt":
        return False
    runtime_keys = ("{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
                    "{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}")
    try:
        import winreg
    except ImportError:  # pragma: no cover - Windows only
        winreg = None  # type: ignore[assignment]
    if winreg is not None:
        for hive_name in ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE"):
            hive = getattr(winreg, hive_name, None)
            if hive is None:
                continue
            for key in runtime_keys:
                for prefix in ("SOFTWARE", r"SOFTWARE\WOW6432Node"):
                    sub = rf"{prefix}\Microsoft\EdgeUpdate\Clients\{key}"
                    try:
                        with winreg.OpenKey(hive, sub) as handle:
                            version, _ = winreg.QueryValueEx(handle, "pv")
                    except OSError:
                        continue
                    if version and str(version) not in ("", "0", "0.0.0.0"):
                        return True
    for base in (os.getenv("ProgramFiles(x86)"), os.getenv("ProgramFiles"),
                 os.getenv("LOCALAPPDATA")):
        if base and Path(base).joinpath("Microsoft", "EdgeWebView", "Application").is_dir():
            return True
    return False


# --------------------------------------------------------------------------- #
# 系統匣
# --------------------------------------------------------------------------- #

def _tray_image():
    """The tray icon: the packaged .ico, else the PWA icon, else nothing."""
    try:
        from PIL import Image
    except Exception:
        return None
    for candidate in (paths.bundle_root() / "packaging" / "icon.ico",
                      paths.bundle_root() / "app" / "static" / "icons" / "icon-192.png",
                      paths.executable_dir() / "packaging" / "icon.ico"):
        try:
            if candidate.is_file():
                with Image.open(candidate) as image:
                    return image.convert("RGBA").resize((64, 64))
        except Exception:
            continue
    return None


def _start_tray(controller: DesktopController, *, url: str, window=None,
                quitting: threading.Event | None = None, data_dir: Path | None = None):
    """A tray icon with 開啟視窗／在瀏覽器開啟／結束, or ``None`` if unavailable."""
    try:
        import pystray
    except Exception as exc:
        _log(f"pystray 無法載入，沒有系統匣圖示：{exc}")
        return None
    image = _tray_image()
    if image is None:
        _log("找不到系統匣圖示檔，略過系統匣。")
        return None

    quitting = quitting or threading.Event()

    def _open(icon, item=None):
        if window is not None:
            try:
                window.show()
                return
            except Exception as exc:
                _log(f"無法顯示視窗，改用瀏覽器：{exc}")
        _open_app_window(url)

    def _open_browser(icon, item=None):
        try:
            webbrowser.open(url)
        except Exception:
            _open_app_window(url)

    def _open_folder(icon, item=None):
        if data_dir is None:
            return
        try:
            if os.name == "nt":
                os.startfile(str(data_dir))  # type: ignore[attr-defined]
            else:
                webbrowser.open(data_dir.as_uri())
        except Exception as exc:
            _log(f"無法開啟資料夾：{exc}")

    def _quit(icon, item=None):
        quitting.set()
        _log("使用者從系統匣結束 MuseHub。")
        try:
            icon.stop()
        except Exception:
            pass
        if window is not None:
            try:
                window.destroy()
            except Exception as exc:
                _log(f"關閉視窗失敗：{exc}")

    menu = pystray.Menu(
        pystray.MenuItem("開啟 MuseHub 視窗", _open, default=True),
        pystray.MenuItem("在瀏覽器開啟", _open_browser),
        pystray.MenuItem("開啟資料夾", _open_folder, enabled=data_dir is not None),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("結束 MuseHub", _quit),
    )
    try:
        icon = pystray.Icon("MuseHub", image, f"{APP_TITLE} — {url}", menu)
        threading.Thread(target=_icon_run, args=(icon,), name="musehub-tray",
                         daemon=True).start()
        return icon
    except Exception as exc:
        _log(f"系統匣建立失敗：{exc}")
        return None


def _icon_run(icon) -> None:
    try:
        icon.run()
    except Exception:
        logging.getLogger("musehub.desktop").exception("系統匣執行緒結束")


def _stop_tray(icon) -> None:
    if icon is None:
        return
    with contextlib.suppress(Exception):
        icon.stop()


# --------------------------------------------------------------------------- #
# 視窗
# --------------------------------------------------------------------------- #

def _run_window(controller: DesktopController, *, url: str, data_dir: Path) -> int:
    """Foreground window: pywebview on WebView2, or an ``--app`` browser window."""
    if not webview2_available():
        _log("找不到 Edge WebView2，改用 Edge/Chrome 獨立視窗。")
        return _run_browser_window(controller, url=url, data_dir=data_dir)

    try:
        import webview
    except Exception as exc:
        _log(f"pywebview 無法載入（{exc}），改用 Edge/Chrome 獨立視窗。")
        return _run_browser_window(controller, url=url, data_dir=data_dir)

    quitting = threading.Event()
    state: dict = {"tray": None}

    try:
        window = webview.create_window(APP_TITLE, url, width=1280, height=880,
                                       min_size=(900, 620))
    except Exception as exc:
        _log(f"建立視窗失敗（{exc}），改用 Edge/Chrome 獨立視窗。")
        return _run_browser_window(controller, url=url, data_dir=data_dir)

    def _on_closing():
        # X → hide to the tray, so the server, the Muse connections and the
        # phone on the same Wi-Fi keep running. 結束 from the tray really quits.
        if quitting.is_set() or state["tray"] is None:
            return False
        with contextlib.suppress(Exception):
            window.hide()
        return True

    with contextlib.suppress(Exception):
        window.events.closing += _on_closing

    state["tray"] = _start_tray(controller, url=url, window=window, quitting=quitting,
                                data_dir=data_dir)
    try:
        webview.start(gui="edgechromium", debug=False, private_mode=False,
                      storage_path=str(data_dir / "webview"))
        return 0
    except Exception as exc:
        _log(f"獨立視窗啟動失敗（{exc}），改用 Edge/Chrome 獨立視窗。")
        return _run_browser_window(controller, url=url, data_dir=data_dir)
    finally:
        _stop_tray(state["tray"])


def _run_browser_window(controller: DesktopController, *, url: str,
                        data_dir: Path) -> int:
    """Fallback: an ``--app`` browser window; the tray keeps the process alive."""
    quitting = threading.Event()
    opened = _open_app_window(url, profile_dir=data_dir / "browser-profile")
    tray = _start_tray(controller, url=url, window=None, quitting=quitting,
                       data_dir=data_dir)
    if tray is None:
        _message_box(
            "MuseHub 已在背景執行。\n\n"
            f"網址：{url}\n"
            f"資料夾：{data_dir}\n\n"
            "這個版本無法建立系統匣圖示，要結束請用「工作管理員」結束 MuseHub.exe。",
            error=False)
        while not quitting.is_set():
            time.sleep(0.5)
        return 0
    if not opened:
        _message_box(f"找不到 Edge 或 Chrome。\n請用瀏覽器開啟：{url}", error=True)
    while not quitting.is_set():
        time.sleep(0.3)
    return 0


# --------------------------------------------------------------------------- #
# 啟動模式
# --------------------------------------------------------------------------- #

def _serve_headless(*, version: str, host: str, port: int, data_dir: Path,
                    env_path: Path) -> int:
    """No window at all: banner on stdout, uvicorn on the main thread.

    ``env_path`` is part of the runner signature; the password state is read
    from the app itself once it has been built.
    """
    from app.config import Settings
    from app.main import create_app

    local_only = is_loopback(host)
    lan_ip = host if local_only else detect_lan_ip()
    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{lan_ip or '127.0.0.1'}:{port}"

    if port_in_use(host, port):
        _report_and_hold(f"連接埠 {port} 已被其他程式占用。請改用：MuseHub.exe --port {port + 1}")
        return 1

    try:
        settings = Settings.from_env()
        app = create_app(settings)
    except RuntimeError as exc:
        _report_and_hold(str(exc))
        return 1

    _print(startup_banner(version=version, local_url=local_url, lan_url=lan_url,
                          data_dir=data_dir,
                          password_enabled=app.state.security.is_password_enabled(),
                          local_only=local_only))

    try:
        import uvicorn

        server = uvicorn.Server(uvicorn.Config(
            app, host=host, port=port, log_level="info", access_log=False,
            log_config=None, server_header=False))
        server.run()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        _report_and_hold(f"啟動時發生網路錯誤：{exc}")
        return 1
    _print("\nMuseHub 已停止。")
    return 0


def _serve_desktop(*, version: str, host: str, port: int, data_dir: Path,
                   env_path: Path) -> int:
    """The double-clicked experience: independent window + tray."""
    from app.config import Settings
    from app.main import create_app

    if port_in_use(host, port):
        _report_and_hold(f"連接埠 {port} 已被其他程式占用。\n\n"
                         f"請改用：MuseHub.exe --port {port + 1}")
        return 1

    try:
        settings = Settings.from_env()
    except RuntimeError as exc:
        _report_and_hold(str(exc))
        return 1

    holder: list[DesktopController] = []

    def app_factory():
        controller = holder[0] if holder else None
        return create_app(settings, desktop=controller)

    controller = DesktopController(app_factory, host=host, port=port,
                                   env_path=env_path)
    holder.append(controller)
    try:
        controller.start()
    except Exception as exc:
        _report_and_hold(f"無法啟動 MuseHub 伺服器：{exc}")
        return 1

    status = controller.status()
    _print(startup_banner(version=version, local_url=status["local_url"],
                          lan_url=status["lan_url"] or status["local_url"],
                          data_dir=data_dir,
                          password_enabled=password_configured(settings),
                          local_only=not status["lan_enabled"]))
    try:
        code = _run_window(controller, url=status["local_url"], data_dir=data_dir)
    finally:
        controller.stop()
    _log("MuseHub 已停止。")
    return code


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _ensure_std_streams()
    if os.name == "nt" and any(a in ("-h", "--help", "--version") for a in argv):
        # Answer where the user typed the flag, not into a missing console.
        _attach_parent_console()
    enable_utf8_console()
    args = build_parser().parse_args(argv)

    from app.main import VERSION

    if args.version:
        _print(f"{APP_TITLE} {VERSION}")
        return 0

    if args.data_dir:
        os.environ["HUB_DATA_DIR"] = args.data_dir
    data_dir = paths.data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _report_and_hold(f"無法建立資料夾 {data_dir}：{exc}")
        return 1
    os.environ.setdefault("MUSEHUB_DB", str(data_dir / "musehub.db"))
    os.environ.setdefault("HUB_UPLOAD_DIR", str(data_dir / "uploads"))
    setup_log_file(data_dir)

    env_path = paths.env_file()
    bootstrap_env(env_path)
    # 桌面版一律允許「沒有密碼」啟動：全新安裝就是免密碼，設定密碼後以資料庫為準。
    os.environ["HUB_ALLOW_NO_PASSWORD"] = "1"

    host = resolve_host(args.host)
    port = resolve_port(args.port)

    headless = args.no_browser or _env_flag("HUB_NO_BROWSER")
    runner = _serve_headless if headless else _serve_desktop
    try:
        return runner(version=VERSION, host=host, port=port, data_dir=data_dir,
                      env_path=env_path)
    except KeyboardInterrupt:
        return 0


def _run_guarded() -> int:
    """Keep the process alive on a double-clicked exe when something fails."""
    try:
        return main()
    except SystemExit:
        raise
    except BaseException:
        text = traceback.format_exc()
        try:
            _ensure_std_streams()
        except Exception:
            pass
        _print(text)
        if paths.is_frozen():
            _report_and_hold("MuseHub 發生未預期的錯誤，詳細訊息已寫入 data\\musehub.log。")
        return 1


if __name__ == "__main__":
    sys.exit(_run_guarded())
