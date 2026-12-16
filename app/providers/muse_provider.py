"""muse.ai provider: one account, one Noise tunnel, one Muse conversation per
chat room.

Muse has no streaming API: a prompt is posted with ``/chat/stream``
(fire-and-forget) and replies are read back from ``/chat/history``. We poll,
and emit the growing text as deltas so the UI shows a live reply.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import re
import time
import uuid
from pathlib import Path

from ..attachments import safe_filename
from ..muse import protocol
from ..muse.cookies import CookieParseError, mask, parse_cookies
from ..muse.errors import (
    MuseAuthError,
    MuseError,
    MuseGatewayError,
    MuseTimeoutError,
    MuseTransportError,
    MuseUnavailableError,
)
from .base import BaseProvider, ProviderError, ReplyContext

log = logging.getLogger("musehub.muse")

# Reuse a tunnel for a few minutes at most. A long-lived value (900 s) left
# stale tunnels in place; any request on a socket the VM had already reset then
# failed at WS_SEND. 200 s bounds that window without reconnecting on every
# turn of a conversation.
IDLE_CLOSE_SECONDS = 200

# Silence that ends a reply Muse has explicitly marked as finished. A reply that
# is still being written waits ``muse_quiet_seconds`` instead; this short settle
# window only covers the last poll or two after ``status="complete"``.
FINAL_SETTLE_SECONDS = 2.0

# Requests that can be repeated after the tunnel died *during the response*
# without duplicating a side effect (the VM may already have processed them).
_REPEATABLE = frozenset({"session.rename", "chat.mark_seen", "chat.cancel",
                         "fs.write", "fs.stat", "fs.rename"})

_DESCRIPTIONS = {
    "chat.history": "讀取 Muse 對話",
    "chat.stream": "送出訊息到 Muse",
    "chat.cancel": "取消 Muse 回覆",
    "session.start": "建立 Muse 對話",
    "session.rename": "改名 Muse 對話",
    "media.raw": "下載 Muse 檔案",
    "fs.write": "上傳檔案到 Muse",
}

_DISCONNECT_HINTS = ("ws_send", "ws_recv", "connection reset", "broken pipe",
                     "connection aborted", "websocket is closed",
                     "websocketclosed", "connection closed", "session closed")


def _describe(method: str) -> str:
    return _DESCRIPTIONS.get(method, f"呼叫 {method}")


def _repeatable(method: str) -> bool:
    """True when re-sending the request cannot duplicate a side effect."""
    route = protocol.ROUTES.get(method) or {}
    return route.get("http") == "GET" or method in _REPEATABLE


def _looks_like_disconnect(exc: BaseException) -> bool:
    """A raw curl/WebSocket failure that means the tunnel is gone."""
    if type(exc).__module__.split(".")[0] == "curl_cffi":
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in text for hint in _DISCONNECT_HINTS)


def _is_timeout(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return "timeout" in text or "timed out" in text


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
        """Return a live tunnel. Callers must already hold ``self._lock``.

        Never call ``close()`` from here: it takes ``self._lock`` again, and an
        ``asyncio.Lock`` is not reentrant. Doing so made the first request after
        a >15 minute pause wait on a lock the same coroutine already held, which
        froze the whole room forever (v1.3.0 bug, fixed in 1.3.1).
        """
        if self.gw is not None and time.monotonic() - self._last_used > IDLE_CLOSE_SECONDS:
            await self._drop()
        if self.gw is None:
            self.gw = await asyncio.to_thread(
                protocol.Gateway, self.cookies, vm_id=(self.bot.get("vm_id") or None))
        self._last_used = time.monotonic()
        return self.gw

    async def call(self, method: str, *, timeout: float | None = None, **kw):
        async with self._lock:
            return await self._run(
                _describe(method),
                lambda gw: gw.call_json(method, timeout=timeout, **kw),
                budget=(timeout or 40) + 5,
                repeatable=_repeatable(method))

    async def send(self, body: dict) -> None:
        async with self._lock:
            # _open only writes the request; it never reads a reply, so an
            # interrupted send means the VM did not get the message. A fresh
            # tunnel may re-send it safely.
            await self._run(
                _describe("chat.stream"),
                lambda gw: gw._open("chat.stream", body=body),
                budget=30)

    async def download(self, ref, *, timeout: float = 300.0) -> bytes:
        """Fetch a workspace file through the Noise tunnel (not plain TLS)."""
        async with self._lock:
            return await self._run(
                _describe("media.raw"),
                lambda gw: gw.download_file(ref, timeout=timeout),
                budget=timeout + 10,
                repeatable=True)

    async def _run(self, what: str, fn, *, budget: float, repeatable: bool = False):
        """Run one tunnel operation, rebuilding a dropped tunnel once.

        Muse's gateway resets an account's WebSocket from time to time, even
        in the middle of an active conversation (v1.3.1 reported this as
        ``回覆失敗（CurlError）: Failed to WS_SEND, curl: (55)``). The old code
        only knew about MuseError subclasses, so a CurlError escaped, the dead
        tunnel stayed cached and *every* later turn of that account failed on
        the same socket until something else rebuilt it. Here the tunnel is
        dropped and one retry runs on a fresh connection.

        A retry is safe when the failure happened while sending (nothing of the
        request reached the VM) or when the method may be repeated. A failure
        while reading a non-repeatable request (``session.start``) is reported
        instead, so a message is never posted twice.
        """
        for attempt in (1, 2):
            gw = await self._connect()
            try:
                return await asyncio.wait_for(asyncio.to_thread(fn, gw), timeout=budget)
            except asyncio.TimeoutError:
                # The worker thread is still inside the tunnel; drop it so the
                # next request starts on a fresh socket instead of racing the
                # abandoned reader for the same frames.
                await self._drop()
                raise MuseTimeoutError(f"{what}等待 Muse 回應逾時。") from None
            except MuseTransportError as exc:
                await self._drop()
                if attempt == 1 and (exc.stage == "send" or repeatable):
                    log.warning("muse tunnel dropped: bot=%s what=%s stage=%s -> reconnect",
                                self.bot.get("id"), what, exc.stage)
                    continue
                raise MuseUnavailableError(
                    f"與 Muse 的連線中斷（{what}），已自動重新連線但仍失敗，請再送出一次。") from None
            except (MuseUnavailableError, MuseTimeoutError):
                await self._drop()
                raise
            except MuseGatewayError as exc:
                # The VM answers 502/503/504 while it restarts or is overloaded;
                # one more try a moment later usually goes through and keeps a
                # group discussion from losing a turn.
                if exc.gateway_status in (502, 503, 504) and attempt == 1 and repeatable:
                    log.warning("muse VM busy: bot=%s what=%s status=%s -> retry",
                                self.bot.get("id"), what, exc.gateway_status)
                    await asyncio.sleep(1.5)
                    continue
                # A protocol-level error (-1) or 401/403 poisons the socket; a
                # 404 (missing session) is about one request, keep the tunnel.
                if exc.gateway_status < 0 or exc.gateway_status in (401, 403):
                    await self._drop()
                raise
            except Exception as exc:  # safety net: a raw curl error must not reach the UI
                if not _looks_like_disconnect(exc):
                    raise
                await self._drop()
                if _is_timeout(exc):
                    raise MuseTimeoutError(f"{what}等待 Muse 回應逾時。") from None
                if attempt == 1:
                    log.warning("muse socket error: bot=%s what=%s err=%s -> reconnect",
                                self.bot.get("id"), what, type(exc).__name__)
                    continue
                raise MuseUnavailableError(
                    f"與 Muse 的連線中斷（{what}），已自動重新連線但仍失敗，請再送出一次。") from None

    async def write_file(self, path: str, data: bytes) -> dict:
        """Write bytes into the account's VM workspace via POST /fs/write."""
        body = {
            "path": path,
            "data_base64": base64.b64encode(data).decode("ascii"),
            "overwrite": True,
            "append": False,
            "create_parent": True,
        }
        return await self.call("fs.write", body=body, timeout=120)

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


# Status strings that really mean "this reply is finished".
_FINAL_STATUSES = frozenset({"complete", "completed", "done", "finished", "final"})


def _is_final_status(status) -> bool:
    """True only when Muse reports that this message is finished.

    ``payload.status`` is a *string*, so the old ``bool(status)`` marked every
    non-empty value as final — ``"streaming"``, ``"in_progress"``,
    ``"pending"``, ``"generating"`` included. The poll loop then treated the
    reply as done and returned after 2 s of silence, cutting a long reply in
    half (v1.4.8: the text stopped at ``結論：`` while Muse kept generating).
    Only a real boolean ``True`` or one of ``_FINAL_STATUSES`` may finish a
    reply early; a missing or unknown status keeps waiting for silence.
    """
    if isinstance(status, bool):
        return status
    if not isinstance(status, str):
        return False
    return status.strip().lower() in _FINAL_STATUSES


def collect_replies(events: list[dict], baseline: int) -> list[tuple[int, str, bool]]:
    """Return (seq, text, final) for genuine assistant replies, newest state."""
    known: dict[str, tuple[int, str, bool]] = {}
    for ev in events:
        if not _is_genuine_reply(ev, baseline):
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        key = str(payload.get("message_id") or ev.get("message_id") or ev.get("seq"))
        known[key] = (int(ev.get("seq") or 0), _event_text(ev),
                      _is_final_status(payload.get("status")))
    return [known[k] for k in sorted(known, key=lambda k: known[k][0])]


_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")


def event_resources(ev: dict) -> list[dict]:
    """Downloadable files referenced by one Muse history event.

    Generated media arrives as ``payload.data.images[] / videos[] / files[]``
    entries with a ``sandbox://workspace/...`` path (or a media URL), or as a
    ``sandbox://`` link in ``fallback_text``. ``delta.presentation`` events use
    the same resources. The shape follows nikships/muse-cli's event_resources.
    """
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    if payload.get("role") == "user":
        return []
    found: dict[str, dict] = {}

    def add(item, kind: str) -> None:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original") or ""
        if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        if item.get("missing"):
            return
        row = found.setdefault(path, {"path": path, "kind": kind})
        row.setdefault("kind", kind)
        for key in ("mime", "byte_len", "label", "filename"):
            if item.get(key) is not None and row.get(key) is None:
                row[key] = item[key]

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for key, value in data.items():
        if isinstance(value, list):
            for item in value:
                add(item, key.rstrip("s"))
        elif isinstance(value, dict) and value.get("path"):
            add(value, key)
    for source in (ev.get("resources"), payload.get("resources")):
        for item in source or []:
            add(item, "resource")
    for text in (payload.get("fallback_text"), data.get("fallback_text"),
                 payload.get("display_text"), payload.get("content")):
        if isinstance(text, str):
            for link in _SANDBOX_RE.findall(text):
                add(link, "link")
    return list(found.values())


def resource_name(res: dict, path: str) -> str:
    path_name = Path(path.split("?", 1)[0].rstrip("/")).name
    name = res.get("label") or res.get("filename") or path_name or "muse-output"
    # A caption like "Generated image" has no extension; borrow the file's own
    # so the attachment store can classify it.
    if "." not in str(name) and "." in path_name:
        name = f"{name}{Path(path_name).suffix}"
    return safe_filename(name, fallback="muse-output")


def resource_mime(res: dict, name: str) -> str:
    mime = res.get("mime") or ""
    if mime:
        return mime
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class MuseProvider(BaseProvider):
    kind = "muse"

    def __init__(self, bot: dict, settings):
        super().__init__(bot, settings)
        self.account = MuseAccount(bot, settings)
        self._session_mode = bot.get("muse_session_mode") or "per_room"
        self._media_tasks: set[asyncio.Task] = set()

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
        for task in list(self._media_tasks):
            task.cancel()
        self._media_tasks.clear()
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

    async def _history(self, session_id: str | None, limit: int = 50) -> list[dict]:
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

    # -- attachments -------------------------------------------------------
    async def _prepare_items(self, ctx: ReplyContext) -> list[dict]:
        """Build chat.stream items: images inline, files in the VM workspace.

        Muse's web client sends image attachments inline as base64
        (``type=image``, ``mime_type``, ``data_base64``, ``filename``); larger
        images and documents go into the workspace via POST /fs/write and are
        referenced with the same ``[image|file:<mime> workspace/<path>]``
        notation the web app itself writes into message text.
        """
        items: list[dict] = []
        notes: list[str] = []
        for att in ctx.attachments or []:
            local = att.get("path")
            name = att.get("name") or "附件"
            if not local:
                continue
            try:
                data = Path(local).read_bytes()
            except OSError:
                notes.append(f"（{name} 讀取失敗）")
                continue
            mime = att.get("mime") or (mimetypes.guess_type(name)[0]
                                       or "application/octet-stream")
            kind = att.get("kind") or "file"
            # fs.write itself is fine, but a >15 MB JSON body would exceed the
            # Noise frame budget (256 chunks); keep workspace uploads modest.
            if len(data) > 10 * 1024 * 1024:
                notes.append(f"（{name} 超過 10 MB，未上傳到 Muse VM，請改用其他模型）")
                continue
            if kind == "image" and len(data) <= 3_500_000:
                items.append({"type": "image", "mime_type": mime,
                              "data_base64": base64.b64encode(data).decode("ascii"),
                              "filename": name})
                notes.append(f"（附上圖片：{name}）")
                continue
            remote = f"workspace/uploads/{uuid.uuid4().hex[:8]}-{safe_filename(name)}"
            try:
                await self.account.write_file(remote, data)
            except MuseError as exc:
                notes.append(f"（{name} 無法寫入 Muse VM：{exc}）")
                continue
            tag = "image" if kind == "image" else "file"
            notes.append(f"[{tag}:{mime} {remote}]")
            notes.append(f"（{name} 已放到 {remote}，請直接讀取這個檔案）")
        text = ctx.transcript
        if notes:
            text += "\n\n[本次附上的附件]\n" + "\n".join(notes)
        items.append({"type": "text", "text": text})
        return items

    def _spawn_media_watch(self, ctx: ReplyContext, session_id: str | None,
                           baseline: int) -> None:
        timeout = float(getattr(self.settings, "muse_media_timeout", 0) or 0)
        if timeout <= 0 or not ctx.add_attachment:
            return
        task = asyncio.create_task(self._watch_media(ctx, session_id, baseline, timeout))
        self._media_tasks.add(task)
        task.add_done_callback(self._media_tasks.discard)

    async def _watch_media(self, ctx: ReplyContext, session_id: str | None,
                           baseline: int, timeout: float) -> None:
        """Collect generated images/files that arrive after the text reply.

        Muse delivers generated media as a separate assistant event about 20 s
        after the text, so the reply must not wait for it; this task polls the
        history in the background and hands each new file to the hub.
        """
        deadline = time.monotonic() + timeout
        idle = float(getattr(self.settings, "muse_media_idle", 25.0) or 25.0)
        idle_deadline: float | None = None
        seen: set[str] = set()
        interval = max(0.5, float(self.settings.muse_poll_interval or 1.5) * 2)
        while time.monotonic() < deadline:
            if ctx.cancelled():
                return
            if idle_deadline and time.monotonic() >= idle_deadline:
                return
            await asyncio.sleep(interval)
            try:
                events = await self._history(session_id, 50)
            except MuseError:
                continue
            new: list[dict] = []
            for ev in events:
                if int(ev.get("seq") or 0) <= baseline:
                    continue
                if ev.get("event_name") not in ("message.assistant", "delta.presentation"):
                    continue
                for res in event_resources(ev):
                    if res["path"] not in seen:
                        new.append(res)
            for res in new:
                seen.add(res["path"])
                name = resource_name(res, res["path"])
                mime = resource_mime(res, name)
                try:
                    data = await self.account.download(res["path"])
                except MuseError:
                    continue
                if not data:
                    continue
                if len(data) > int(getattr(self.settings, "max_upload_bytes", 0) or 0):
                    continue
                saved = await ctx.emit_attachment(data, name, mime)
                if saved:
                    idle_deadline = time.monotonic() + idle
            if new and idle_deadline is None:
                idle_deadline = time.monotonic() + idle

    # -- streaming reply ---------------------------------------------------
    async def stream(self, ctx: ReplyContext):
        await self._prepare()
        session_id = await self._ensure_session(ctx)
        body_base = {"node_id": self.bot.get("node_id") or "", "capabilities": {}}
        items = await self._prepare_items(ctx)

        def body_for(sid: str | None) -> dict:
            body = {"items": items, **body_base}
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
        # A reply Muse has not marked as finished may pause for a long time in
        # the middle (thinking, tool calls, writing a long analysis), so silence
        # only ends it after ``muse_quiet_seconds`` (default 30 s).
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
                # 50 events, not 15: a long reply with many tool/progress events
                # would push the assistant message out of a 15-event window and
                # look like "nothing new" while Muse was still writing.
                events = await self._history(session_id, 50)
            except MuseError:
                continue
            replies = collect_replies(events, baseline)
            if not replies:
                if got_any and time.monotonic() - last_change >= quiet:
                    self._spawn_media_watch(ctx, session_id, baseline)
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
                # An explicit "complete" ends the turn quickly; anything else
                # waits the full quiet window.
                needed = min(quiet, FINAL_SETTLE_SECONDS) if final_flag else quiet
                if time.monotonic() - last_change >= needed:
                    self._spawn_media_watch(ctx, session_id, baseline)
                    return
        self._spawn_media_watch(ctx, session_id, baseline)
        if not emitted:
            raise MuseTimeoutError(
                f"Muse 在 {self.settings.muse_reply_timeout:.0f} 秒內沒有回覆，"
                "可能仍在雲端執行；可稍後在 Muse 網頁確認。")
