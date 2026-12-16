"""Environment configuration for MuseHub."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import paths


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


@dataclass
class Settings:
    db_path: str = "/data/musehub.db"
    password: str = ""
    secret: str = ""
    host: str = "0.0.0.0"
    port: int = 8080
    user_name: str = "使用者"
    session_days: int = 30
    muse_reply_timeout: float = 240.0
    muse_poll_interval: float = 1.5
    muse_quiet_seconds: float = 30.0
    api_timeout: float = 300.0
    reply_watchdog_seconds: float = 0.0
    history_limit: int = 50
    max_bot_replies_per_turn: int = 20
    muse_login_ttl: float = 300.0
    upload_dir: str = ""
    max_upload_bytes: int = 25 * 1024 * 1024
    muse_media_timeout: float = 120.0
    muse_media_idle: float = 25.0
    allow_no_password: bool = False
    cookie_secure: bool = field(default=None)  # type: ignore[assignment]
    # 定時討論：每幾秒檢查一次排程、錯過幾分鐘內還可以補跑
    schedule_tick_seconds: float = 20.0
    schedule_grace_minutes: float = 15.0

    @classmethod
    def from_env(cls) -> "Settings":
        cert = os.getenv("HUB_COOKIE_SECURE")
        # Docker/systemd deployments keep the historical /data default; a
        # double-clicked MuseHub.exe must not try to create C:\data, so its
        # database lives in <exe folder>/data (see app/paths.py).
        default_db = os.getenv("MUSEHUB_DB") or os.getenv("HUB_DB_PATH")
        if not default_db:
            default_db = str(paths.default_db_path()) if paths.is_frozen() else "/data/musehub.db"
        s = cls(
            db_path=default_db,
            password=os.getenv("HUB_PASSWORD", "").strip(),
            secret=os.getenv("HUB_SECRET", "").strip(),
            host=os.getenv("HUB_HOST", "0.0.0.0"),
            port=_int("HUB_PORT", _int("PORT", 8080)),
            user_name=os.getenv("HUB_USER_NAME", "使用者").strip() or "使用者",
            session_days=_int("HUB_SESSION_DAYS", 30),
            muse_reply_timeout=_float("MUSE_REPLY_TIMEOUT", 240.0),
            muse_poll_interval=_float("MUSE_POLL_INTERVAL", 1.5),
            muse_quiet_seconds=_float("MUSE_QUIET_SECONDS", 30.0),
            api_timeout=_float("API_REPLY_TIMEOUT", 300.0),
            reply_watchdog_seconds=_float("HUB_REPLY_WATCHDOG", 0.0),
            history_limit=_int("HUB_HISTORY_LIMIT", 50),
            max_bot_replies_per_turn=_int("HUB_MAX_REPLIES", 20),
            muse_login_ttl=_float("MUSE_LOGIN_TTL", 300.0),
            max_upload_bytes=_int("HUB_MAX_UPLOAD_MB", 25) * 1024 * 1024,
            muse_media_timeout=_float("MUSE_MEDIA_TIMEOUT", 120.0),
            muse_media_idle=_float("MUSE_MEDIA_IDLE", 25.0),
            allow_no_password=_bool("HUB_ALLOW_NO_PASSWORD", False),
            cookie_secure=(None if cert is None else cert.strip().lower() in ("1", "true", "yes")),
            schedule_tick_seconds=_float("HUB_SCHEDULE_TICK", 20.0),
            schedule_grace_minutes=_float("HUB_SCHEDULE_GRACE", 15.0),
        )
        if not s.password and not s.allow_no_password:
            raise RuntimeError(
                "HUB_PASSWORD 未設定。這個環境是伺服器部署（Docker／systemd），會把 Muse "
                "Cookie 與 API Key 保管在伺服器上並對外開放，必須設定登入密碼才能啟動。"
                "桌面版（MuseHub.exe）預設免密碼，由桌面入口自行允許；"
                "本機測試可設 HUB_ALLOW_NO_PASSWORD=1。")
        if not s.secret:
            # Deriving from the password keeps restarts stable without an extra
            # variable, but changing the password then makes stored secrets
            # unreadable — documented in README.
            s.secret = "password-derived:" + (s.password or "no-password")
        # No password is a valid state (fresh desktop install): the gate stays
        # open until the user sets one from 設定 → 🔑 登入密碼.
        base = Path(s.db_path).parent
        base.mkdir(parents=True, exist_ok=True)
        s.upload_dir = os.getenv("HUB_UPLOAD_DIR") or str(base / "uploads")
        Path(s.upload_dir).mkdir(parents=True, exist_ok=True)
        return s

    @property
    def cookie_secure_effective(self) -> bool:
        """Force ``Secure`` on the session cookie, or leave it to the request.

        * ``HUB_COOKIE_SECURE=1`` → always Secure (online deployment behind TLS);
        * ``HUB_COOKIE_SECURE=0`` / unset → the request decides, which is what
          makes the same build work both at ``https://hub.example.com`` and at
          ``http://192.168.1.23:8080`` from a phone on the same Wi-Fi.

        A ``https://`` ``HUB_PUBLIC_URL`` still turns it on for deployments that
        set that variable (main.py logs the decision at startup).
        """
        if self.cookie_secure is not None:
            return self.cookie_secure
        return bool(os.getenv("HUB_PUBLIC_URL", "").startswith("https://"))
