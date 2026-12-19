"""MuseHub — multi-account Muse + AI messaging hub (FastAPI application)."""

import asyncio
import json
import os
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .attachments import AttachmentError, AttachmentStore, public_attachment
from .config import Settings
from .db import AUTO_MODES, BOT_KINDS, Database
from .hub import EventBus, Hub
from .muse.browser_login import BrowserLoginError, BrowserLoginManager
from .muse.cookies import CookieParseError, parse_cookies
from .muse.errors import MuseError
from .paths import static_dir
from .providers import KINDS, ProviderRegistry
from .providers.base import ProviderError
from .scheduler import (DEFAULT_TIMEZONE, SCHEDULE_TYPES, ScheduleError, Scheduler,
                        build_schedule_fields, compute_next_run, to_iso)
from .security import MIN_PASSWORD_LENGTH, SESSION_COOKIE, Security

BASE_DIR = Path(__file__).resolve().parent
# Frozen (.exe) builds keep the front-end under sys._MEIPASS/app/static; both
# layouts resolve through app/paths.py.
STATIC_DIR = static_dir()
VERSION = "1.4.9"


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _wants_https(request: Request) -> bool:
    """Is the browser talking to us over TLS (directly or via a proxy)?"""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto.split(",")[0].strip().lower() == "https"


def _session_cookie_secure(settings: Settings, request: Request) -> bool:
    """Decide ``Secure`` per request so LAN ``http://`` logins are not dropped.

    The cookie jar of every browser refuses to store a ``Secure`` cookie that
    arrived over plain HTTP, which would silently make the login form loop on a
    phone opening ``http://192.168.x.x:8080``. An explicit
    ``HUB_COOKIE_SECURE``/``HUB_PUBLIC_URL=https://`` still forces it on.
    """
    return bool(settings.cookie_secure_effective or _wants_https(request))


def create_app(settings: Settings | None = None, *, desktop=None) -> FastAPI:
    """Build the ASGI app.

    ``desktop`` is the ``app.desktop.DesktopController`` of a double-clicked
    MuseHub.exe; when it is given, the LAN switch endpoints are registered and
    ``/api/me`` tells the front-end to show 設定 → 手機區網連線.

    Login is optional: while no password is configured (no ``HUB_PASSWORD`` and
    no hash in the database) the app opens straight into the main screen, and
    the gate only starts once the user sets one from 設定 → 🔑 登入密碼.
    """
    settings = settings or Settings.from_env()
    db = Database(settings.db_path)
    if not settings.upload_dir:
        settings.upload_dir = str(Path(settings.db_path).parent / "uploads")
    store = AttachmentStore(settings.upload_dir)
    security = Security(settings.password, settings.secret, settings.session_days,
                        store=db)
    bus = EventBus()
    registry = ProviderRegistry(settings)
    hub = Hub(db, settings, registry, bus, security, store=store)
    login_manager = BrowserLoginManager(ttl_seconds=settings.muse_login_ttl)
    scheduler = Scheduler(db, hub, bus, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        login_manager.start_sweeper()
        scheduler.start()
        try:
            yield
        finally:
            await scheduler.aclose()
            await login_manager.aclose()
            await registry.close_all()
            db.close()

    app = FastAPI(title="MuseHub", version=VERSION, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.security = security
    app.state.bus = bus
    app.state.hub = hub
    app.state.registry = registry
    app.state.browser_login = login_manager
    app.state.store = store
    app.state.scheduler = scheduler

    # -- auth --------------------------------------------------------------
    def is_authed(request: Request) -> bool:
        # 未設定密碼（全新的桌面版安裝）＝沒有東西好擋：開啟即進入主畫面。
        if not security.is_password_enabled():
            return True
        return security.verify_session(request.cookies.get(SESSION_COOKIE))

    def require_auth(request: Request) -> None:
        if not is_authed(request):
            raise HTTPException(status_code=401, detail="需要登入")

    def require_csrf(request: Request) -> None:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        if request.headers.get("x-musehub") != "1":
            raise HTTPException(status_code=403, detail="缺少 X-MuseHub 標頭")

    app.router.dependencies = []  # explicit per-route dependencies below

    @app.middleware("http")
    async def guards(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            length = request.headers.get("content-length")
            # Uploads get their own (bounded) allowance; JSON bodies stay small.
            limit = settings.max_upload_bytes + 1024 * 1024 \
                if request.url.path == "/api/uploads" else 8 * 1024 * 1024
            if length and length.isdigit() and int(length) > limit:
                return JSONResponse({"detail": "內容過大"}, status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response

    # -- schemas -----------------------------------------------------------
    class LoginIn(BaseModel):
        password: str = Field(min_length=1, max_length=200)

    class ChangePasswordIn(BaseModel):
        current_password: str = Field(min_length=0, max_length=200)
        new_password: str = Field(min_length=0, max_length=200)
        confirm_password: str = Field(min_length=0, max_length=200)

    class BotIn(BaseModel):
        name: str = Field(min_length=1, max_length=40)
        kind: str = "muse"
        emoji: str = Field(default="🤖", max_length=8)
        color: str = Field(default="#6C8CFF", max_length=16)
        model: str = Field(default="", max_length=120)
        base_url: str = Field(default="", max_length=300)
        system_prompt: str = Field(default="", max_length=8000)
        secret: str | None = Field(default=None, max_length=60000)
        enabled: bool = True
        muse_session_mode: str = "per_room"
        account_label: str = Field(default="", max_length=160)

    class BotPatch(BaseModel):
        name: str | None = Field(default=None, min_length=1, max_length=40)
        emoji: str | None = Field(default=None, max_length=8)
        color: str | None = Field(default=None, max_length=16)
        model: str | None = Field(default=None, max_length=120)
        base_url: str | None = Field(default=None, max_length=300)
        system_prompt: str | None = Field(default=None, max_length=8000)
        secret: str | None = Field(default=None, max_length=60000)
        enabled: bool | None = None
        muse_session_mode: str | None = None
        account_label: str | None = Field(default=None, max_length=160)

    class RoomIn(BaseModel):
        kind: str = "group"
        name: str = Field(default="", max_length=60)
        bot_id: str | None = None
        member_ids: list[str] = Field(default_factory=list)
        auto_mode: str = "none"
        default_bot_id: str = ""

    class RoomPatch(BaseModel):
        name: str | None = Field(default=None, max_length=60)
        auto_mode: str | None = None
        default_bot_id: str | None = None
        member_ids: list[str] | None = None

    class MessageIn(BaseModel):
        text: str = Field(default="", max_length=20000)
        attachment_ids: list[str] = Field(default_factory=list, max_length=10)

    class MuseLoginStartIn(BaseModel):
        identifier: str = Field(min_length=1, max_length=200)

    class MuseLoginVerifyIn(BaseModel):
        login_session_id: str = Field(min_length=1, max_length=64)
        secret: str = Field(min_length=1, max_length=200)

    class MuseLoginCancelIn(BaseModel):
        login_session_id: str = Field(default="", max_length=64)

    class ScheduleIn(BaseModel):
        """定時討論：一句內容＋一張時間表（可選有效區間）。"""
        prompt: str = Field(default="", max_length=4000)
        name: str = Field(default="", max_length=60)
        schedule_type: str = "daily"
        time_hhmm: str = Field(default="09:00", max_length=5)
        weekdays: list[int] = Field(default_factory=list, max_length=7)
        interval_minutes: int = 60
        timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=40)
        window_start_hhmm: str = Field(default="", max_length=5)
        window_end_hhmm: str = Field(default="", max_length=5)
        start_date: str = Field(default="", max_length=10)
        end_date: str = Field(default="", max_length=10)
        enabled: bool = True

    class SchedulePatch(BaseModel):
        prompt: str | None = Field(default=None, max_length=4000)
        name: str | None = Field(default=None, max_length=60)
        schedule_type: str | None = None
        time_hhmm: str | None = Field(default=None, max_length=5)
        weekdays: list[int] | None = Field(default=None, max_length=7)
        interval_minutes: int | None = None
        timezone: str | None = Field(default=None, max_length=40)
        window_start_hhmm: str | None = Field(default=None, max_length=5)
        window_end_hhmm: str | None = Field(default=None, max_length=5)
        start_date: str | None = Field(default=None, max_length=10)
        end_date: str | None = Field(default=None, max_length=10)
        enabled: bool | None = None

    # -- public routes -----------------------------------------------------
    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "version": VERSION, "bots": len(db.list_bots())}

    @app.get("/api/login", include_in_schema=False)
    async def login_state(request: Request):
        # No password configured (fresh desktop install) → the front-end goes
        # straight to the main screen; the login page never shows.
        return {"authenticated": is_authed(request), "user_name": settings.user_name,
                "version": VERSION, "desktop": desktop is not None,
                "password_enabled": security.is_password_enabled()}

    def _set_session(response: Response, request: Request) -> None:
        response.set_cookie(
            SESSION_COOKIE, security.issue_session(), max_age=security.session_seconds,
            httponly=True, samesite="lax", secure=_session_cookie_secure(settings, request),
            path="/")

    @app.post("/api/login")
    async def login(body: LoginIn, request: Request, response: Response):
        client = _client_ip(request)
        if security.is_password_enabled():
            if security.rate_limited(client):
                raise HTTPException(status_code=429, detail="嘗試次數過多，請 10 分鐘後再試。")
            if not security.check_password(body.password):
                security.note_failure(client)
                raise HTTPException(status_code=401, detail="密碼不正確。")
            security.clear_failures(client)
        _set_session(response, request)
        return {"ok": True, "user_name": settings.user_name,
                "password_enabled": security.is_password_enabled()}

    @app.post("/api/logout")
    async def logout(response: Response):
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    async def me(request: Request):
        if not is_authed(request):
            raise HTTPException(status_code=401, detail="需要登入")
        return {"authenticated": True, "user_name": settings.user_name, "version": VERSION,
                "desktop": desktop is not None,
                "kinds": [{"value": k, "label": v[0]} for k, v in KINDS.items()],
                "bot_kinds": list(BOT_KINDS),
                "password_enabled": security.is_password_enabled(),
                "password_source": security.password_source,
                "password_changed_at": security.password_changed_at,
                "min_password_length": MIN_PASSWORD_LENGTH,
                "max_upload_bytes": settings.max_upload_bytes,
                "attachment_kinds": ["image", "video", "audio", "file"]}

    @app.post("/api/change-password")
    async def change_password(body: ChangePasswordIn, request: Request, response: Response,
                              _: None = Depends(require_auth)):
        """設定或修改登入密碼。

        尚未設定密碼時（情況 A）只需新密碼與確認；已設定時（情況 B）要先用目前密碼
        驗證。兩種情況都會在這台瀏覽器寫入有效的登入 cookie，設定完不會馬上被踢回登入頁。
        """
        require_csrf(request)
        client = _client_ip(request)
        enabled = security.is_password_enabled()
        if enabled and security.rate_limited(client):
            raise HTTPException(status_code=429, detail="嘗試次數過多，請 10 分鐘後再試。")
        if not body.confirm_password:
            raise HTTPException(status_code=400, detail="請再次輸入新密碼。")
        if body.new_password != body.confirm_password:
            raise HTTPException(status_code=400, detail="兩次輸入的新密碼不一致。")
        if len(body.new_password) < MIN_PASSWORD_LENGTH:
            raise HTTPException(status_code=400,
                                detail=f"新密碼至少需要 {MIN_PASSWORD_LENGTH} 碼。")
        try:
            if enabled:
                if not body.current_password:
                    raise HTTPException(status_code=400, detail="請輸入目前密碼。")
                if not security.check_password(body.current_password):
                    security.note_failure(client)
                    raise HTTPException(status_code=401, detail="目前密碼不正確。")
                if body.new_password == body.current_password:
                    raise HTTPException(status_code=400, detail="新密碼與目前密碼相同，請換一組。")
                security.clear_failures(client)
                changed_at = security.change_password(body.current_password, body.new_password)
            else:
                changed_at = security.set_password(body.new_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _set_session(response, request)
        return {"ok": True, "password_enabled": True,
                "password_source": security.password_source,
                "password_changed_at": changed_at}

    # -- attachments -------------------------------------------------------
    @app.post("/api/uploads")
    async def upload_file(request: Request, file: UploadFile = File(...),
                          _: None = Depends(require_auth)):
        """Store one chat attachment. The browser posts multipart/form-data."""
        require_csrf(request)
        filename = file.filename or "file"
        try:
            saved = await asyncio.to_thread(
                store.save_stream, file.file, filename, file.content_type or "",
                max_bytes=settings.max_upload_bytes)
        except AttachmentError as exc:
            message = str(exc)
            status = 413 if "上限" in message else 400
            raise HTTPException(status_code=status, detail=message) from exc
        finally:
            await file.close()
        row = db.add_attachment(
            att_id=saved["id"], kind=saved["kind"], filename=saved["filename"],
            mime=saved["mime"], size=saved["size"], path=saved["path"],
            sha256=saved.get("sha256") or "", origin="user")
        return {"attachment": public_attachment(row),
                "max_bytes": settings.max_upload_bytes}

    @app.get("/api/media/{att_id}")
    async def get_media(att_id: str, download: int = 0, _: None = Depends(require_auth)):
        row = db.get_attachment(att_id)
        if not row:
            raise HTTPException(status_code=404, detail="找不到附件")
        try:
            path = store.resolve(row["path"])
        except AttachmentError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not path.is_file():
            raise HTTPException(status_code=404, detail="附件檔案不存在")
        inline = row["kind"] in ("image", "video", "audio") and not download
        if row["mime"] == "application/pdf" and not download:
            inline = True
        headers = {"Cache-Control": "private, max-age=86400"}
        if inline:
            headers["Content-Disposition"] = "inline"
        else:
            quoted = urllib.parse.quote(row["filename"], safe="")
            headers["Content-Disposition"] = (
                f"attachment; filename=\"attachment\"; filename*=UTF-8''{quoted}")
        return FileResponse(path, media_type=row["mime"] or "application/octet-stream",
                            headers=headers)

    # -- bots --------------------------------------------------------------
    @app.get("/api/bots")
    async def list_bots(_: None = Depends(require_auth)):
        return {"bots": db.list_bots()}

    @app.post("/api/bots")
    async def create_bot(body: BotIn, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if body.kind not in KINDS:
            raise HTTPException(status_code=400, detail="不支援的機器人類型")
        secret = body.secret or ""
        if body.kind == "muse" and secret:
            try:
                secret = parse_cookies(secret)
            except CookieParseError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        bot = db.create_bot(
            name=body.name.strip(), emoji=body.emoji or "🤖", color=body.color or "#6C8CFF",
            kind=body.kind, model=body.model.strip(), base_url=body.base_url.strip(),
            system_prompt=body.system_prompt, secret_enc=security.encrypt(secret),
            enabled=body.enabled, muse_session_mode=body.muse_session_mode,
            account_label=body.account_label.strip(),
            status="unconfigured" if not secret else "unknown",
            status_detail="尚未測試" if secret else "尚未設定")
        bus.publish("bot.updated", {"bot": bot})
        return {"bot": bot}

    @app.patch("/api/bots/{bot_id}")
    async def patch_bot(bot_id: str, body: BotPatch, request: Request,
                        _: None = Depends(require_auth)):
        require_csrf(request)
        existing = db.get_bot(bot_id)
        if not existing:
            raise HTTPException(status_code=404, detail="找不到機器人")
        fields: dict = {}
        for key in ("name", "emoji", "color", "model", "base_url", "system_prompt",
                    "enabled", "muse_session_mode", "account_label"):
            value = getattr(body, key)
            if value is not None:
                if key == "account_label":
                    value = value.strip()
                fields[key] = value
        if body.secret is not None:
            secret = body.secret.strip()
            if secret:
                if existing["kind"] == "muse":
                    try:
                        secret = parse_cookies(secret)
                    except CookieParseError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                fields["secret_enc"] = security.encrypt(secret)
                fields["status"] = "unknown"
                fields["status_detail"] = "Cookie/Key 已更新，尚未測試"
            elif body.secret == "":
                fields["secret_enc"] = ""
                fields["status"] = "unconfigured"
                fields["status_detail"] = "尚未設定"
        bot = db.update_bot(bot_id, **fields)
        if fields.get("secret_enc") is not None:
            await registry.drop(bot_id)
        if bot:
            bus.publish("bot.updated", {"bot": bot})
        return {"bot": bot}

    @app.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if not db.get_bot(bot_id):
            raise HTTPException(status_code=404, detail="找不到機器人")
        await registry.drop(bot_id)
        db.delete_bot(bot_id)
        bus.publish("bots.changed", {})
        return {"ok": True}

    @app.post("/api/bots/{bot_id}/test")
    async def test_bot(bot_id: str, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        try:
            result = await asyncio.wait_for(hub.test_bot(bot_id), timeout=90)
        except MuseError as exc:
            raise HTTPException(status_code=exc.http_status,
                                detail=f"{exc}") from exc
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="測試逾時（90 秒），請稍後再試。")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="找不到機器人") from exc
        return {"result": result, "bot": db.get_bot(bot_id)}

    # -- Muse email/password login (headless Chromium → cookie) ------------
    def _login_bot(bot_id: str) -> dict:
        bot = db.get_bot(bot_id)
        if not bot:
            raise HTTPException(status_code=404, detail="找不到機器人")
        if bot["kind"] != "muse":
            raise HTTPException(status_code=400, detail="只有 Muse 槽位可以用 Email 登入。")
        return bot

    @app.post("/api/bots/{bot_id}/muse-login/start")
    async def muse_login_start(bot_id: str, body: MuseLoginStartIn, request: Request,
                               _: None = Depends(require_auth)):
        require_csrf(request)
        _login_bot(bot_id)
        manager: BrowserLoginManager = request.app.state.browser_login
        try:
            result = await manager.start(bot_id=bot_id, identifier=body.identifier)
        except BrowserLoginError as exc:
            raise HTTPException(status_code=503 if exc.kind == "unavailable" else 400,
                                detail=str(exc)) from exc
        return result

    @app.post("/api/bots/{bot_id}/muse-login/verify")
    async def muse_login_verify(bot_id: str, body: MuseLoginVerifyIn, request: Request,
                                _: None = Depends(require_auth)):
        require_csrf(request)
        _login_bot(bot_id)
        manager: BrowserLoginManager = request.app.state.browser_login
        try:
            result = await manager.verify(login_session_id=body.login_session_id,
                                          secret=body.secret)
        except BrowserLoginError as exc:
            raise HTTPException(status_code=503 if exc.kind == "unavailable" else 400,
                                detail=str(exc)) from exc
        if result.get("bot_id") and result["bot_id"] != bot_id:
            raise HTTPException(status_code=400,
                                detail="登入流程與這個機器人不符，請重新開始。")
        header = result["header"]
        updates: dict = dict(
            secret_enc=security.encrypt(header), status="unknown",
            status_detail="已透過 Email 登入取得 Cookie，尚未測試")
        identifier = str(result.get("identifier") or "").strip()
        if identifier:
            updates["account_label"] = identifier[:160]
        bot = db.update_bot(bot_id, **updates)
        await registry.drop(bot_id)
        if bot:
            bus.publish("bot.updated", {"bot": bot})
        # Cookie values never travel back to the browser; only their names.
        return {"ok": True, "cookies": result.get("cookies") or [],
                "count": len(result.get("cookies") or []), "bot": bot}

    @app.post("/api/bots/{bot_id}/muse-login/cancel")
    async def muse_login_cancel(bot_id: str, body: MuseLoginCancelIn, request: Request,
                                _: None = Depends(require_auth)):
        require_csrf(request)
        _login_bot(bot_id)
        manager: BrowserLoginManager = request.app.state.browser_login
        closed = await manager.cancel(body.login_session_id or None, bot_id=bot_id)
        return {"ok": True, "cancelled": closed}

    # -- rooms -------------------------------------------------------------
    @app.get("/api/rooms")
    async def list_rooms(_: None = Depends(require_auth)):
        return {"rooms": db.list_rooms()}

    @app.post("/api/rooms")
    async def create_room(body: RoomIn, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if body.kind not in ("direct", "group"):
            raise HTTPException(status_code=400, detail="聊天室類型錯誤")
        if body.auto_mode not in AUTO_MODES:
            raise HTTPException(status_code=400, detail="自動回覆模式錯誤")
        if body.kind == "direct":
            if not body.bot_id:
                raise HTTPException(status_code=400, detail="私人對話需要指定機器人")
            bot = db.get_bot(body.bot_id)
            if not bot:
                raise HTTPException(status_code=404, detail="找不到機器人")
            existing = db.find_direct_room(body.bot_id)
            if existing:
                existing["members"] = [db.get_bot(i) for i in existing["member_ids"]]
                return {"room": existing, "existing": True}
            room = db.create_room(kind="direct", name=body.name or bot["name"],
                                  member_ids=[body.bot_id])
        else:
            member_ids = [i for i in dict.fromkeys(body.member_ids)]
            if not member_ids:
                raise HTTPException(status_code=400, detail="群組至少需要一位成員")
            for mid in member_ids:
                if not db.get_bot(mid):
                    raise HTTPException(status_code=400, detail=f"成員不存在：{mid}")
            default_bot = body.default_bot_id if body.default_bot_id in member_ids else member_ids[0]
            name = body.name.strip() or "新群組"
            room = db.create_room(kind="group", name=name, member_ids=member_ids,
                                  auto_mode=body.auto_mode, default_bot_id=default_bot)
        room["members"] = [b for b in (db.get_bot(i) for i in room["member_ids"]) if b]
        bus.publish("rooms.changed", {})
        return {"room": room}

    @app.patch("/api/rooms/{room_id}")
    async def patch_room(room_id: str, body: RoomPatch, request: Request,
                         _: None = Depends(require_auth)):
        require_csrf(request)
        room = db.get_room(room_id)
        if not room:
            raise HTTPException(status_code=404, detail="找不到聊天室")
        try:
            updated = db.update_room(room_id, name=body.name, auto_mode=body.auto_mode,
                                     default_bot_id=body.default_bot_id,
                                     member_ids=body.member_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="設定值錯誤") from exc
        if updated:
            updated["members"] = [b for b in (db.get_bot(i) for i in updated["member_ids"]) if b]
            bus.publish("room.updated", {"room": updated})
        return {"room": updated}

    @app.delete("/api/rooms/{room_id}")
    async def delete_room(room_id: str, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if not db.get_room(room_id):
            raise HTTPException(status_code=404, detail="找不到聊天室")
        db.delete_room(room_id)
        bus.publish("rooms.changed", {})
        return {"ok": True}

    @app.get("/api/rooms/{room_id}/messages")
    async def room_messages(room_id: str, limit: int = 60, before_id: int | None = None,
                            _: None = Depends(require_auth)):
        if not db.get_room(room_id):
            raise HTTPException(status_code=404, detail="找不到聊天室")
        msgs = db.list_messages(room_id, limit=limit, before_id=before_id)
        return {"messages": msgs, "has_more": len(msgs) >= limit and bool(msgs)}

    @app.post("/api/rooms/{room_id}/messages")
    async def send_message(room_id: str, body: MessageIn, request: Request,
                           _: None = Depends(require_auth)):
        require_csrf(request)
        room = db.get_room(room_id)
        if not room:
            raise HTTPException(status_code=404, detail="找不到聊天室")
        text = body.text.strip()
        if not text and not body.attachment_ids:
            raise HTTPException(status_code=400, detail="請輸入訊息或附上檔案")
        if not room["member_ids"]:
            raise HTTPException(status_code=400, detail="這個聊天室沒有成員")
        rows = db.list_attachments(body.attachment_ids)
        if len(rows) != len(dict.fromkeys(body.attachment_ids)):
            raise HTTPException(status_code=400, detail="附件不存在或已刪除，請重新上傳")
        attachments = [public_attachment(row) for row in rows]
        msg = hub.add_user_message(room_id, text, attachments)
        hub.start_turn(room_id, msg)
        return {"message": msg}

    @app.post("/api/rooms/{room_id}/read")
    async def mark_read(room_id: str, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if not db.get_room(room_id):
            raise HTTPException(status_code=404, detail="找不到聊天室")
        db.mark_read(room_id)
        room = db.get_room(room_id)
        return {"room": room}

    @app.post("/api/rooms/{room_id}/stop")
    async def stop_room(room_id: str, request: Request, _: None = Depends(require_auth)):
        require_csrf(request)
        if not db.get_room(room_id):
            raise HTTPException(status_code=404, detail="找不到聊天室")
        hub.request_stop(room_id)
        return {"ok": True}

    # -- scheduled discussions（定時討論） ---------------------------------
    def _publish_schedules(room_id: str) -> None:
        bus.publish("schedules.changed", {"room_id": room_id})

    def _next_run_text(fields: dict, after=None) -> str | None:
        """下一次時間；``None`` 代表有效區間已經結束（不會再有下一次）。"""
        upcoming = compute_next_run(
            schedule_type=fields["schedule_type"], time_hhmm=fields["time_hhmm"],
            weekdays=fields["weekdays"], interval_minutes=fields["interval_minutes"],
            timezone_name=fields["timezone"],
            window_start_hhmm=fields.get("window_start_hhmm"),
            window_end_hhmm=fields.get("window_end_hhmm"),
            start_date=fields.get("start_date"), end_date=fields.get("end_date"),
            after=after)
        return to_iso(upcoming) if upcoming else None

    def _schedule_now() -> datetime:
        return datetime.now(timezone.utc)

    def _settle_expired(row: dict | None, enabled: bool, next_run: str | None) -> dict | None:
        """有效區間已經過去的排程不留成「啟用但永遠不會跑」。"""
        if not row or not enabled or next_run:
            return row
        return db.update_schedule(row["id"], enabled=False, next_run_at=None,
                                  last_status="expired", last_error="")

    @app.get("/api/rooms/{room_id}/schedules")
    async def list_schedules(room_id: str, _: None = Depends(require_auth)):
        if not db.get_room(room_id):
            raise HTTPException(status_code=404, detail="找不到聊天室")
        return {"schedules": db.list_schedules(room_id=room_id),
                "timezone": DEFAULT_TIMEZONE,
                "schedule_types": list(SCHEDULE_TYPES)}

    @app.post("/api/rooms/{room_id}/schedules")
    async def create_schedule(room_id: str, body: ScheduleIn, request: Request,
                              _: None = Depends(require_auth)):
        require_csrf(request)
        room = db.get_room(room_id)
        if not room:
            raise HTTPException(status_code=404, detail="找不到聊天室")
        try:
            fields = build_schedule_fields(body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        next_run = _next_run_text(fields, _schedule_now()) if fields["enabled"] else None
        row = db.create_schedule(
            room_id=room_id, prompt=fields["prompt"], name=fields["name"],
            schedule_type=fields["schedule_type"], time_hhmm=fields["time_hhmm"],
            weekdays=fields["weekdays"], interval_minutes=fields["interval_minutes"],
            timezone_name=fields["timezone"], enabled=fields["enabled"],
            next_run_at=next_run,
            window_start_hhmm=fields["window_start_hhmm"],
            window_end_hhmm=fields["window_end_hhmm"],
            start_date=fields["start_date"], end_date=fields["end_date"])
        row = _settle_expired(row, fields["enabled"], next_run)
        _publish_schedules(room_id)
        return {"schedule": row}

    @app.patch("/api/schedules/{schedule_id}")
    async def patch_schedule(schedule_id: str, body: SchedulePatch, request: Request,
                             _: None = Depends(require_auth)):
        require_csrf(request)
        existing = db.get_schedule(schedule_id)
        if not existing:
            raise HTTPException(status_code=404, detail="找不到定時討論")
        provided = {k: v for k, v in body.model_dump().items() if v is not None}
        try:
            fields = build_schedule_fields(provided, base=existing)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        changed_timing = any(k in provided for k in
                            ("schedule_type", "time_hhmm", "weekdays",
                             "interval_minutes", "timezone", "window_start_hhmm",
                             "window_end_hhmm", "start_date", "end_date"))
        was_enabled = bool(existing["enabled"])
        next_run = existing.get("next_run_at")
        if not fields["enabled"]:
            next_run = None
        elif changed_timing or not was_enabled or not next_run:
            next_run = _next_run_text(fields, _schedule_now())
        row = db.update_schedule(schedule_id, next_run_at=next_run, **fields)
        row = _settle_expired(row, fields["enabled"], next_run)
        _publish_schedules(existing["room_id"])
        return {"schedule": row}

    @app.delete("/api/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: str, request: Request,
                              _: None = Depends(require_auth)):
        require_csrf(request)
        existing = db.get_schedule(schedule_id)
        if not existing:
            raise HTTPException(status_code=404, detail="找不到定時討論")
        db.delete_schedule(schedule_id)
        _publish_schedules(existing["room_id"])
        return {"ok": True}

    @app.post("/api/schedules/{schedule_id}/run")
    async def run_schedule(schedule_id: str, request: Request,
                           _: None = Depends(require_auth)):
        """立即執行一次（測試用；不動下次時間、不計次數）. """
        require_csrf(request)
        try:
            message = scheduler.run_now(schedule_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ScheduleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "message": message}

    # -- live events -------------------------------------------------------
    @app.get("/api/events")
    async def events(request: Request, _: None = Depends(require_auth)):
        async def gen():
            yield "retry: 3000\n\n"
            async for item in bus.subscribe():
                if await request.is_disconnected():
                    break
                payload = json.dumps(item, ensure_ascii=False, default=str)
                yield f"id: {item['id']}\nevent: {item['event']}\ndata: {payload}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # -- desktop-only routes (no-op for the Docker image) ------------------
    # Registered before the SPA catch-all below, which would otherwise answer
    # /api/desktop/* with 404.
    if desktop is not None:
        from .desktop_api import register_desktop_routes

        register_desktop_routes(app, desktop)
        app.state.desktop = desktop

    # -- static / PWA ------------------------------------------------------
    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        return FileResponse(STATIC_DIR / "manifest.webmanifest",
                            media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache",
                                     "Service-Worker-Allowed": "/"})

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        icon = STATIC_DIR / "icons" / "icon-192.png"
        if icon.exists():
            return FileResponse(icon, media_type="image/png")
        return Response(status_code=204)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        page = STATIC_DIR / "index.html"
        if not page.exists():
            return HTMLResponse("<h1>MuseHub</h1><p>static/index.html missing</p>")
        return FileResponse(page, media_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/{path:path}", include_in_schema=False)
    async def spa_fallback(path: str):
        if path.startswith("api/"):
            raise HTTPException(status_code=404, detail="not found")
        root = STATIC_DIR.resolve()
        try:
            candidate = (root / path).resolve()
        except (OSError, ValueError):
            candidate = root / "index.html"
        if path and candidate.is_file() and str(candidate).startswith(str(root) + os.sep):
            return FileResponse(candidate)
        return FileResponse(root / "index.html", media_type="text/html")

    return app


app = None if os.getenv("MUSEHUB_NO_AUTOAPP") == "1" else create_app()  # type: ignore[assignment]
