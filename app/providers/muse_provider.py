"""muse.ai provider: one account, one Noise tunnel, one Muse conversation per
chat room.

Muse has no streaming API: a prompt is posted with ``/chat/stream``
(fire-and-forget) and replies are read back from ``/chat/history``. We poll,
and emit the growing text as deltas so the UI shows a live reply.
"""

from __future__ import annotations

import asyncio
import threading
import time

from ..muse import protocol
from ..muse.cookies import CookieParseError, mask, parse_cookies
from ..muse.errors import (
    MuseAuthError,
    MuseError,
    MuseGatewayError,
    MuseTimeoutError,
    MuseUnavailableError,
)
from .base import BaseProvider, ProviderError, ReplyContext

IDLE_CLOSE_SECONDS = 900


class MuseAccount:
    """Owns the connector for one account; serialises all requests."""

    def __init__(self, bot: dict, settings):
        self.bot = bot
        self.settings = settings
        self.cookies = ""
        self.gw: protocol.Gateway | None = None
        self._lock = asyncio.Lock()
        self._last_used = 0.0

    # -- connection --------------------------------------------------------
    async def _connect(self) -> protocol.Gateway:
        if self.gw is not None and time.monotonic() - self._last_used > IDLE_CLOSE_SECONDS:
            await self.close()
        if self.gw is None:
            self.gw = await asyncio.to_thread(
                protocol.Gateway, self.cookies, vm_id=(self.bot.get("vm_id") or None))
        self._last_used = time.monotonic()
        return self.gw

    async def call(self, method: str, *, timeout: float | None = None, **kw):
        async with self._lock:
            gw = await self._connect()
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(gw.call_json, method, timeout=timeout, **kw),
                    timeout=(timeout or 40) + 5)
            except (MuseUnavailableError, MuseTimeoutError):
                await self._drop()
                raise
            except MuseGatewayError as exc:
                # A protocol-level error (-1) or 401 poisons the socket; a 404
                # (missing session) is about one request, keep the tunnel.
                if exc.gateway_status < 0 or exc.gateway_status == 401:
                    await self._drop()
                raise

    async def send(self, body: dict) -> None:
        async with self._lock:
            gw = await self._connect()
            await asyncio.wait_for(asyncio.to_thread(gw._open, "chat.stream", body=body), 30)

    async def _drop(self) -> None:
        gw, self.gw = self.gw, None
        if gw is not None:
            await asyncio.to_thread(gw.close)

    async def close(self) -> None:
        async with self._lock:
            await self._drop()


def _event_text(ev: dict) -> str:
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    text = payload.get("display_text") or payload.get("content") or ""
    return text if isinstance(text, str) else ""


def _is_genuine_reply(ev: dict, baseline: int) -> bool:
    if ev.get("event_name") != "message.assistant":
        return False
    if int(ev.get("seq") or 0) <= baseline:
        return False
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    # Proactive pushes (Telegram drafts, task updates) quote themselves.
    if ev.get("reply_to_message_id") or payload.get("reply_to_message_id"):
        return False
    return bool(_event_text(ev).strip())


def collect_replies(events: list[dict], baseline: int) -> list[tuple[int, str, bool]]:
    """Return (seq, text, final) for genuine assistant replies, newest state."""
    known: dict[str, tuple[int, str, bool]] = {}
    for ev in events:
        if not _is_genuine_reply(ev, baseline):
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        key = str(payload.get("message_id") or ev.get("message_id") or ev.get("seq"))
        known[key] = (int(ev.get("seq") or 0), _event_text(ev), bool(payload.get("status")))
    return [known[k] for k in sorted(known, key=lambda k: known[k][0])]


class MuseProvider(BaseProvider):
    kind = "muse"

    def __init__(self, bot: dict, settings):
        super().__init__(bot, settings)
        self.account = MuseAccount(bot, settings)
        self._session_mode = bot.get("muse_session_mode") or "per_room"

    async def _prepare(self) -> None:
        raw = self.bot.get("secret") or ""
        if not raw:
            raise ProviderError("這個 Muse 帳號還沒貼上 Cookie。請到「設定 → 機器人」貼上。",
                                kind="auth")
        try:
            self.account.cookies = parse_cookies(raw)
        except CookieParseError as exc:
            raise ProviderError(str(exc), kind="auth") from exc

    async def aclose(self) -> None:
        await self.account.close()

    # -- test --------------------------------------------------------------
    async def test(self) -> dict:
        await self._prepare()
        started = time.monotonic()
        info = await asyncio.to_thread(protocol.fetch_session_info, self.account.cookies)
        access = await asyncio.to_thread(protocol.fetch_access_token, self.account.cookies)
        vm_id = info["vm_id"]
        await asyncio.to_thread(protocol.fetch_hatch_token, self.account.cookies, access, vm_id)
        gw = await asyncio.to_thread(protocol.Gateway, self.account.cookies, vm_id=vm_id)
        try:
            data = await asyncio.to_thread(
                gw.call_json, "chat.history", body={"limit": 1}, timeout=30)
            events = data.get("chat_events", []) if isinstance(data, dict) else []
        finally:
            await asyncio.to_thread(gw.close)
        elapsed = round((time.monotonic() - started) * 1000)
        return {
            "ok": True,
            "detail": f"連線成功：VM {vm_id}，主對話最近 {len(events)} 則事件，{elapsed} ms。",
            "info": {"vm_id": vm_id, "latency_ms": elapsed, "events": len(events),
                     "cookies": mask(self.account.cookies)},
        }

    # -- sessions ----------------------------------------------------------
    async def _ensure_session(self, ctx: ReplyContext) -> str | None:
        if self._session_mode == "main":
            return None
        if ctx.session_id is not None:
            return ctx.session_id or None
        bot_id = self.bot["id"]
        try:
            res = await self.account.call(
                "session.start",
                body={"method": "/api/session/start",
                      "params": {"origin": "fresh", "lifecycle": "persistent"}},
                timeout=30)
            sid = (res or {}).get("session_id") or (res or {}).get("id") or ""
        except MuseError as exc:
            # Not fatal: fall back to the account's main chat and remember it
            # so we do not retry on every message.
            if ctx.save_session:
                await ctx.save_session("")
            if ctx.on_status:
                await ctx.on_status("ok", f"使用主對話（無法建立獨立對話：{exc}）")
            return None
        if not sid:
            if ctx.save_session:
                await ctx.save_session("")
            return None
        if ctx.save_session:
            await ctx.save_session(sid)
        title = f"MuseHub · {ctx.room.get('name') or '聊天室'}"
        try:
            await self.account.call("session.rename",
                                    body={"session_id": sid, "title": title}, timeout=20)
        except MuseError:
            pass
        return sid

    async def _history(self, session_id: str | None, limit: int = 15) -> list[dict]:
        body: dict = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        data = await self.account.call("chat.history", body=body, timeout=30)
        return data.get("chat_events", []) if isinstance(data, dict) else []

    async def _new_session(self, ctx: ReplyContext) -> str | None:
        """Create a fresh Muse conversation for this room (after a deletion)."""
        try:
            res = await self.account.call(
                "session.start",
                body={"method": "/api/session/start",
                      "params": {"origin": "fresh", "lifecycle": "persistent"}},
                timeout=30)
        except MuseError:
            return None
        sid = (res or {}).get("session_id") or (res or {}).get("id") or ""
        if sid and ctx.save_session:
            await ctx.save_session(sid)
        return sid or None

    # -- streaming reply ---------------------------------------------------
    async def stream(self, ctx: ReplyContext):
        await self._prepare()
        session_id = await self._ensure_session(ctx)
        body_base = {"node_id": self.bot.get("node_id") or "", "capabilities": {}}

        def body_for(sid: str | None) -> dict:
            body = {"items": [{"type": "text", "text": ctx.transcript}], **body_base}
            if sid:
                body["session_id"] = sid
            return body

        try:
            events = await self._history(session_id, 1)
            await self.account.send(body_for(session_id))
        except MuseGatewayError as exc:
            # The conversation may have been deleted in the Muse app; start a
            # new one once instead of failing the message.
            if exc.gateway_status == 404 and session_id:
                session_id = await self._new_session(ctx)
                events = await self._history(session_id, 1)
                await self.account.send(body_for(session_id))
            else:
                raise
        baseline = max((int(e.get("seq") or 0) for e in events), default=0)

        poll = max(0.5, self.settings.muse_poll_interval)
        quiet = max(2.0, self.settings.muse_quiet_seconds)
        deadline = time.monotonic() + self.settings.muse_reply_timeout
        emitted = ""
        last_change = time.monotonic()
        got_any = False
        final_flag = False
        while time.monotonic() < deadline:
            if ctx.cancelled():
                return
            await asyncio.sleep(poll)
            try:
                events = await self._history(session_id, 15)
            except MuseError:
                continue
            replies = collect_replies(events, baseline)
            if not replies:
                if got_any and time.monotonic() - last_change >= quiet:
                    return
                continue
            full = "\n\n".join(text for _seq, text, _final in replies).strip()
            final_flag = all(final for _seq, _text, final in replies)
            if full and full != emitted:
                if full.startswith(emitted):
                    delta = full[len(emitted):]
                elif emitted.startswith(full):
                    delta = ""          # a shorter re-send, nothing new
                else:
                    delta = ("\n\n" + full) if emitted else full
                emitted = full
                last_change = time.monotonic()
                got_any = True
                yield delta
            elif got_any:
                needed = 2.0 if final_flag else quiet
                if time.monotonic() - last_change >= needed:
                    return
        if not emitted:
            raise MuseTimeoutError(
                f"Muse 在 {self.settings.muse_reply_timeout:.0f} 秒內沒有回覆，"
                "可能仍在雲端執行；可稍後在 Muse 網頁確認。")
