"""Desktop-only runtime: the LAN switch, its ``.env`` memory and the QR code.

MuseHub ships in two shapes from one code base: a Docker image behind a reverse
proxy, and ``MuseHub.exe`` on a Windows desktop. Only the exe needs what lives
here:

* the listener starts on ``127.0.0.1``, so nothing on the Wi-Fi can reach it
  until the user asks for that in 設定 → 手機區網連線;
* flipping the switch rebinds the real socket (``127.0.0.1`` ↔ ``0.0.0.0``)
  and remembers the choice in ``.env`` (``HUB_LAN_ENABLED``), because binding
  is the security boundary — filtering requests behind a ``0.0.0.0`` listener
  would leave the port open to the whole network;
* the settings page gets a QR code for ``http://<lan-ip>:<port>`` as SVG or
  PNG, drawn locally (``qrcode``), never through an outside service.

The HTTP endpoints that expose this live in ``app/desktop_api.py`` and are only
registered when ``create_app(..., desktop=...)`` is given a controller, so the
online Docker deployment keeps exactly the same routes as before.
"""

from __future__ import annotations

import io
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, MutableMapping

logger = logging.getLogger("musehub.desktop")

LOOPBACK_HOST = "127.0.0.1"
LAN_HOST = "0.0.0.0"
ENV_KEY = "HUB_LAN_ENABLED"
DEFAULT_PORT = 8080

_TRUE = ("1", "true", "yes", "on")


class ServerStartError(RuntimeError):
    """The listener could not be opened (port in use, no permission, …)."""


# --------------------------------------------------------------------------- #
# 開關值 / 位址
# --------------------------------------------------------------------------- #
def truthy(value: object) -> bool:
    return str(value or "").strip().lower() in _TRUE


def lan_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """``HUB_LAN_ENABLED=1`` in the environment (or ``.env``) means 0.0.0.0."""
    environ = os.environ if environ is None else environ
    return truthy(environ.get(ENV_KEY, ""))


def is_loopback(host: str) -> bool:
    """True for the addresses that only this machine can reach."""
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "::1", "[::1]")


def normalise_host(host: str) -> str:
    host = (host or "").strip()
    return host or LOOPBACK_HOST


def update_env_file(path: Path, updates: Mapping[str, str]) -> bool:
    """Set ``KEY=value`` lines in ``.env``; everything else stays as written.

    Comments, ordering and values the user added by hand survive, so the file
    stays the thing a user can open in Notepad and understand.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeDecodeError):
        return False

    out: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        key = _env_line_key(raw)
        if key and key in updates and key not in seen:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(raw)

    missing = [key for key in updates if key not in seen]
    if missing:
        if out and out[-1].strip():
            out.append("")
        if any(_env_line_key(line) for line in out):
            out.append("# 以下由 MuseHub 設定頁寫入")
        out.extend(f"{key}={updates[key]}" for key in missing)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def _env_line_key(line: str) -> str:
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return ""
    key = stripped.split("=", 1)[0].strip()
    if key.lower().startswith("export "):
        key = key[7:].strip()
    return key


def detect_lan_ip(timeout: float = 0.4) -> str:
    """The IPv4 address a phone on the same Wi-Fi should use.

    Connecting a UDP socket to a public address sends no packet; it only makes
    the OS pick the interface it would use for the internet, which is the one
    the phone can reach. Falls back to hostname resolution, then loopback.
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
    return LOOPBACK_HOST


# --------------------------------------------------------------------------- #
# QR Code（本機產生，不外連）
# --------------------------------------------------------------------------- #
def _qr_image(text: str, box_size: int = 8):
    import qrcode

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2,
                       box_size=box_size)
    qr.add_data(text)
    qr.make(fit=True)
    return qr


def qr_svg(text: str) -> bytes:
    """A self-contained SVG of ``text`` — no Pillow, no network."""
    import qrcode.image.svg

    image = _qr_image(text).make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue()


def qr_png(text: str, box_size: int = 8) -> bytes:
    """PNG for anything that cannot render SVG (older phones' share sheets)."""
    image = _qr_image(text, box_size).make_image()
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# 監聽器
# --------------------------------------------------------------------------- #
class UvicornListener:
    """One uvicorn server on its own thread, startable/stoppable on demand.

    Each start builds a fresh FastAPI application through ``app_factory``: the
    app's lifespan closes the SQLite handle on shutdown, so rebinding cannot
    reuse the previous instance.
    """

    def __init__(self, app_factory: Callable[[], object], host: str, port: int,
                 *, log_level: str = "info"):
        self._app_factory = app_factory
        self.host = host
        self.port = port
        self.log_level = log_level
        self._server = None
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 25.0) -> None:
        import uvicorn

        app = self._app_factory()
        config = uvicorn.Config(app, host=self.host, port=self.port,
                                log_level=self.log_level, access_log=False,
                                log_config=None, server_header=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=self._run, args=(server,),
                                  name="musehub-http", daemon=True)
        thread.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server.started:
                self._server, self._thread = server, thread
                return
            if not thread.is_alive():
                break
            time.sleep(0.02)

        server.should_exit = True
        thread.join(5)
        raise ServerStartError(f"無法在 {self.host}:{self.port} 啟動（連接埠可能已被其他程式占用）")

    def stop(self, timeout: float = 10.0) -> None:
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is None:
            return
        server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    @staticmethod
    def _run(server) -> None:
        try:
            server.run()
        except SystemExit:
            # uvicorn exits with SystemExit(1) when the port cannot be bound.
            pass
        except BaseException:  # a dead HTTP thread must not kill the window
            logger.exception("HTTP 伺服器執行緒結束")


class DesktopController:
    """Owns the listener the desktop build runs behind its window."""

    def __init__(self, app_factory: Callable[[], object], *,
                 host: str = LOOPBACK_HOST, port: int = DEFAULT_PORT,
                 env_path: Path | str | None = None,
                 server_factory: Callable[..., object] | None = None,
                 ip_resolver: Callable[[], str] = detect_lan_ip,
                 switch_delay: float = 0.35,
                 environ: MutableMapping[str, str] | None = None):
        self._app_factory = app_factory
        self.host = normalise_host(host)
        self.port = int(port)
        self.env_path = Path(env_path) if env_path else None
        self._server_factory = server_factory or UvicornListener
        self._ip_resolver = ip_resolver
        self._switch_delay = switch_delay
        self._environ = os.environ if environ is None else environ
        self._lock = threading.RLock()
        self._idle = threading.Event()
        self._idle.set()
        self._server = None
        self._pending_target: str | None = None
        self._last_error = ""

    # -- state ---------------------------------------------------------
    @property
    def lan_enabled(self) -> bool:
        return not is_loopback(self.host)

    @property
    def switching(self) -> bool:
        return not self._idle.is_set()

    @property
    def last_error(self) -> str:
        return self._last_error

    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def lan_ip(self) -> str:
        return self._ip_resolver()

    def lan_url(self) -> str:
        """``http://192.168.x.x:8080`` while open, ``""`` while loopback-only."""
        if not self.lan_enabled:
            return ""
        ip = self.lan_ip()
        return "" if is_loopback(ip) else f"http://{ip}:{self.port}"

    def status(self) -> dict:
        lan = self.lan_enabled
        ip = self.lan_ip() if lan else ""
        # A machine with no network answers with its loopback address: there is
        # no phone URL to show then, and the settings page says so.
        phone_ip = "" if is_loopback(ip) else ip
        pending = self._pending_target
        return {
            "desktop": True,
            "lan_enabled": lan,
            "host": self.host,
            "port": self.port,
            "local_url": self.local_url(),
            "lan_url": f"http://{phone_ip}:{self.port}" if phone_ip else "",
            "lan_ip": phone_ip,
            "switching": self.switching,
            "pending_lan_enabled": (not is_loopback(pending)) if pending else None,
            "error": self._last_error,
        }

    # -- lifecycle -----------------------------------------------------
    def start(self, timeout: float = 25.0) -> None:
        with self._lock:
            self._last_error = ""
            self._start_locked(self.host, timeout)

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            self._stop_locked(timeout)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until no switch is in flight (used by tests and by shutdown)."""
        return self._idle.wait(timeout)

    def _start_locked(self, host: str, timeout: float) -> None:
        listener = self._server_factory(self._app_factory, host, self.port)
        listener.start(timeout=timeout)
        self._server = listener

    def _stop_locked(self, timeout: float = 10.0) -> None:
        listener, self._server = self._server, None
        if listener is not None:
            try:
                listener.stop(timeout=timeout)
            except Exception:  # stopping must never raise into a request
                logger.exception("關閉伺服器時發生錯誤")

    # -- switch --------------------------------------------------------
    def switch(self, enable: bool) -> dict:
        """Ask for the LAN listener to be opened (``True``) or closed.

        Returns the state right away: the actual rebind stops the old socket,
        so the HTTP reply has to be on its way out before that happens. The
        settings page polls ``GET /api/desktop/lan`` until ``switching`` is
        false and then shows either the phone URL or ``error``.
        """
        target = LAN_HOST if enable else LOOPBACK_HOST
        with self._lock:
            self._last_error = ""
            if self.switching:
                return self.status()
            if target == self.host:
                self._persist(enable)
                return self.status()
            self._pending_target = target
            self._idle.clear()
        threading.Thread(target=self._switch_worker, args=(target,),
                         name="musehub-lan-switch", daemon=True).start()
        return self.status()

    def _switch_worker(self, target: str) -> None:
        previous = self.host
        error = ""
        try:
            if self._switch_delay:
                # Let the "switching" reply leave the socket we are about to close.
                time.sleep(self._switch_delay)
            with self._lock:
                self._stop_locked()
                try:
                    self._start_locked(target, timeout=25.0)
                except ServerStartError as exc:
                    error = str(exc)
                if error:
                    try:
                        self._start_locked(previous, timeout=25.0)
                        error = f"{error}；已回到原本的 {previous}，請換一個連接埠或結束占用該埠的程式。"
                    except ServerStartError as exc:  # pragma: no cover - rare
                        error = f"{error}；也無法回到 {previous}：{exc}"
                else:
                    with self._lock:
                        self.host = target
                    if not self._persist(target != LOOPBACK_HOST):
                        error = "已切換，但寫入 .env 失敗，下次啟動不會記住這個設定。"
        except Exception as exc:  # never leave the switch stuck
            error = f"切換失敗：{exc}"
            logger.exception("切換區網監聽位址失敗")
        finally:
            self._last_error = error
            with self._lock:
                self._pending_target = None
                self._idle.set()

    def _persist(self, enable: bool) -> bool:
        value = "1" if enable else "0"
        self._environ[ENV_KEY] = value
        if self.env_path is None:
            return True
        ok = update_env_file(self.env_path, {ENV_KEY: value})
        if not ok:
            logger.warning("無法寫入 .env（%s），設定只在這次執行有效", self.env_path)
        return ok
