"""MuseHub 桌面啟動入口 — 雙擊即用，手機用同一個網址連進來。

`MuseHub.exe`（PyInstaller）與 `python desktop_entry.py` 都走這裡：

1. 把 `data/` 與 `.env` 放在「執行檔旁邊」，不是程式碼目錄，也不是 %TEMP%，
   所以重開、換版本、整包複製到另一台電腦，資料都還在。
2. 第一次啟動若沒有 `.env`（或裡面沒有密碼），自動產生一組 `HUB_SECRET`
   與隨機密碼寫進 `.env`，並在終端機印出來；之後可在設定頁改密碼。
3. 監聽 `0.0.0.0:8080`，印出本機網址、手機區網網址、終端機 QR Code 與
   防火牆提示，讓手機掃一下就能用。
4. `HUB_NO_BROWSER=1`（或 `--no-browser`）不自動開瀏覽器，方便自動化測試。
"""

from __future__ import annotations

import argparse
import os
import secrets
import socket
import sys
import threading
import traceback
import webbrowser
from pathlib import Path
from typing import Mapping, MutableMapping

from app import paths

# desktop_entry builds the FastAPI app itself with the settings it just
# bootstrapped; stop app.main from also creating one at import time with the
# default (Linux/Docker) paths. Must happen before app.main is imported.
os.environ.setdefault("MUSEHUB_NO_AUTOAPP", "1")

APP_TITLE = "MuseHub"
PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
DEFAULT_PORT = 8080
DEFAULT_HOST = "0.0.0.0"

_ENV_HEADER = """\
# MuseHub 設定檔（MuseHub.exe 第一次啟動時自動建立）
# 這個檔案和執行檔放在一起；整個資料夾（MuseHub.exe + data/ + .env）就是你的備份。
# 改完存檔後重新啟動 MuseHub.exe 即生效。

# 登入密碼。可在網頁右上角「設定 → 修改密碼」改掉，改過後以資料庫內的為準。
"""


# --------------------------------------------------------------------------- #
# 密碼 / 隨機金鑰
# --------------------------------------------------------------------------- #

def generate_password(groups: int = 4, size: int = 4) -> str:
    """A readable password: ``K7QF-3M9P-XR2D-8TZW`` (no 0/O/1/I to mistype)."""
    chunks = ["".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(size))
              for _ in range(groups)]
    return "-".join(chunks)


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

    Precedence: real environment variables > ``.env`` > freshly generated.
    Existing ``.env`` values are copied into ``environ`` with ``setdefault`` so
    a value the user exported for this run still wins.
    """
    environ = os.environ if environ is None else environ
    existing = load_env_file(env_path)
    for key, value in existing.items():
        environ.setdefault(key, value)

    generated: dict[str, str] = {}
    if not (environ.get("HUB_SECRET") or "").strip():
        generated["HUB_SECRET"] = secrets.token_hex(32)
    if not (environ.get("HUB_PASSWORD") or "").strip():
        generated["HUB_PASSWORD"] = generate_password()
    for key, value in generated.items():
        environ[key] = value

    if generated and write:
        try:
            write_env_file(env_path, {**existing, **generated})
        except OSError:
            # Read-only folder (e.g. Program Files): still starts, just not
            # remembered. The banner tells the user the password.
            generated.setdefault("_write_failed", "1")
    return generated


# --------------------------------------------------------------------------- #
# 區網位址 / QR
# --------------------------------------------------------------------------- #

def detect_lan_ip(timeout: float = 0.4) -> str:
    """The IPv4 address a phone on the same Wi-Fi should use.

    Connecting a UDP socket to a public address does not send a packet; it only
    makes the OS pick the interface it would use for the internet, which is the
    one the phone can reach. Falls back to hostname resolution, then loopback.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        ip = ""
    finally:
        sock.close()
    if ip and not ip.startswith("127."):
        return ip
    try:
        for candidate in socket.gethostbyname_ex(socket.gethostname())[2]:
            if candidate and not candidate.startswith(("127.", "169.254.")):
                return candidate
    except OSError:
        pass
    return "127.0.0.1"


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
# 終端機輸出
# --------------------------------------------------------------------------- #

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


def startup_banner(*, version: str, local_url: str, lan_url: str, data_dir: Path,
                   generated: Mapping[str, str], env_path: Path,
                   password_from_env: bool, show_qr: bool = True,
                   local_only: bool = False) -> str:
    """The block printed once the server is about to listen."""
    rule = "=" * 62
    thin = "-" * 62
    out: list[str] = [rule, f"  {APP_TITLE} {version}  已啟動（Windows 版）", thin,
                      f"  本機開啟：  {local_url}"]
    if local_only:
        out.append("  手機開啟：  （未開放：目前只監聽本機，要用手機請用預設的 --host 0.0.0.0）")
    else:
        out.append(f"  手機開啟：  {lan_url}")
        if lan_url.split("//")[-1].split(":")[0] in ("127.0.0.1", "localhost"):
            out.append("              （沒有偵測到區網 IP，請確認這台電腦已連上 Wi-Fi／網路線）")
        else:
            out.append("              （手機連同一個 Wi-Fi，或直接掃下面的 QR Code）")
    out.append(f"  資料位置：  {data_dir}")
    if "HUB_PASSWORD" in generated:
        out.append(f"  登入密碼：  {generated['HUB_PASSWORD']}   ← 自動產生，已存到 .env")
    elif password_from_env:
        out.append(f"  登入密碼：  .env 內的 HUB_PASSWORD（如需重設請刪掉 .env 再啟動）")
    else:
        out.append("  登入密碼：  使用 .env 內的 HUB_PASSWORD")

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
        "  ※ 這個視窗關掉就等於關閉 MuseHub；要停止請按 Ctrl+C 或直接關視窗。",
        rule,
    ])
    return "\n".join(out)


def _print(text: str) -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        # Very old console without UTF-8: drop the box drawing, keep the URLs.
        print(text.encode("ascii", "replace").decode("ascii"), flush=True)


def _pause(message: str) -> None:
    try:
        input(message)
    except (EOFError, KeyboardInterrupt):
        pass


# --------------------------------------------------------------------------- #
# 啟動
# --------------------------------------------------------------------------- #

def _env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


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
        description="MuseHub 桌面版：啟動後用瀏覽器開啟，手機可透過同一個 Wi-Fi 連線。")
    parser.add_argument("--host", default="", help=f"監聽位址（預設 {DEFAULT_HOST}，"
                                                   "只給本機用可設 127.0.0.1）")
    parser.add_argument("--port", type=int, default=0, help=f"連接埠（預設 {DEFAULT_PORT}）")
    parser.add_argument("--data-dir", default="", help="資料夾（資料庫、上傳檔、.env 所在）")
    parser.add_argument("--no-browser", action="store_true",
                        help="不要自動開瀏覽器（等同 HUB_NO_BROWSER=1）")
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    enable_utf8_console()

    from app.main import VERSION

    if args.version:
        print(f"{APP_TITLE} {VERSION}")
        return 0

    if args.data_dir:
        os.environ["HUB_DATA_DIR"] = args.data_dir
    data_dir = paths.data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"無法建立資料夾 {data_dir}：{exc}")
        return 1
    os.environ.setdefault("MUSEHUB_DB", str(data_dir / "musehub.db"))
    os.environ.setdefault("HUB_UPLOAD_DIR", str(data_dir / "uploads"))

    env_path = paths.env_file()
    generated = bootstrap_env(env_path)
    password_from_env = "HUB_PASSWORD" not in generated

    host = (args.host or os.getenv("HUB_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST
    port = resolve_port(args.port)
    local_only = host in ("127.0.0.1", "localhost", "::1")
    lan_ip = host if local_only else detect_lan_ip()
    lan_host = lan_ip or "127.0.0.1"
    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{lan_host}:{port}"

    if port_in_use(host, port):
        print(f"連接埠 {port} 已被其他程式占用。請改用：MuseHub.exe --port {port + 1}")
        if paths.is_frozen():
            _pause("按 Enter 結束…")
        return 1

    from app.config import Settings
    from app.main import create_app

    settings = Settings.from_env()
    app = create_app(settings)

    _print(startup_banner(version=VERSION, local_url=local_url, lan_url=lan_url,
                          data_dir=data_dir, generated=generated, env_path=env_path,
                          password_from_env=password_from_env, local_only=local_only))

    open_browser = not (args.no_browser or _env_flag("HUB_NO_BROWSER"))
    if open_browser:
        def _open() -> None:
            try:
                webbrowser.open(local_url)
            except Exception:
                pass
        threading.Timer(1.5, _open).start()

    try:
        import uvicorn

        server = uvicorn.Server(uvicorn.Config(
            app, host=host, port=port, log_level="info", access_log=False,
            log_config=None, server_header=False))
        server.run()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f"啟動時發生網路錯誤：{exc}")
        if paths.is_frozen():
            _pause("按 Enter 結束…")
        return 1
    print("\nMuseHub 已停止。")
    return 0


def _run_guarded() -> int:
    """Keep the console window open on a double-clicked exe when something fails."""
    try:
        return main()
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        if paths.is_frozen():
            _pause("\n發生錯誤，請把上面的訊息截圖回報。按 Enter 結束…")
        return 1


if __name__ == "__main__":
    sys.exit(_run_guarded())
