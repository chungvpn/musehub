"""Chat orchestration: who answers, with what context, and how replies land.

Rules that keep a group from turning into an endless bot argument:

* Only messages typed by the user trigger replies. Bots never trigger bots,
  so an "all members" turn is one bounded pass, not a loop.
* An ``@mention`` always wins over the group's auto-reply mode.
* ``@all`` and the group's ``discuss`` auto mode run two bounded passes over
  the members (A -> B -> A -> B) so the room can actually discuss; Stop cuts
  the passes that have not started yet.
* Each bot sees the room so far as ``[speaker]: text`` lines, including the
  replies generated earlier in the same turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Iterable

from .attachments import AttachmentStore, public_attachment
from .config import Settings as HubSettings
from .db import now_iso
from .providers.base import ProviderError, ReplyContext
from .providers import ProviderRegistry
from .security import Security


class EventBus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self._seq = 0

    def publish(self, event: str, data: dict) -> None:
        self._seq += 1
        payload = {"id": self._seq, "event": event, "data": data}
        for q in list(self._subs):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def subscribe(self):
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subs.discard(q)


def _mention_pattern(name: str) -> re.Pattern:
    return re.compile(r"[@＠]" + re.escape(name) + r"(?=$|[\s,，。.!！?？:：;；、)\]}」』])",
                      re.IGNORECASE)


ALL_TOKENS = ("@all", "@ALL", "@所有人", "@全部", "@everyone", "＠all", "＠所有人")

log = logging.getLogger("musehub.hub")

# How many bounded passes an @all / auto_mode="discuss" turn makes over the
# members. Two passes is enough for each member to answer the others once
# without letting the room turn into an endless bot argument.
DISCUSSION_ROUNDS = 2


def extract_mentions(text: str, members: Iterable[dict]) -> tuple[list[str], bool]:
    """Return (bot ids in the order they were mentioned, mention-all used)."""
    members = list(members)
    found: list[tuple[int, str]] = []
    for bot in members:
        name = (bot.get("name") or "").strip()
        if not name:
            continue
        m = _mention_pattern(name).search(text)
        if m:
            found.append((m.start(), bot["id"]))
    all_used = any(tok in text for tok in ALL_TOKENS)
    found.sort()
    ids: list[str] = []
    for _pos, bid in found:
        if bid not in ids:
            ids.append(bid)
    return ids, all_used


def plan_responders(room: dict, members: list[dict], text: str) -> list[dict]:
    """Which bots should answer this user message, in order.

    A discussion turn (@all, or a group whose auto mode is "discuss") answers
    with every enabled member, then repeats the member order for a second
    pass. A lone member only speaks once.
    """
    enabled = [b for b in members if b.get("enabled", True)]
    if not enabled:
        return []
    if room["kind"] == "direct":
        return enabled[:1]
    mentioned, all_used = extract_mentions(text, enabled)
    by_id = {b["id"]: b for b in enabled}

    def discussion() -> list[dict]:
        return list(enabled) if len(enabled) == 1 else list(enabled) * DISCUSSION_ROUNDS

    if all_used and not mentioned:
        return discussion()
    if mentioned:
        return [by_id[i] for i in mentioned if i in by_id]
    mode = room.get("auto_mode") or "none"
    if mode == "discuss":
        return discussion()
    if mode == "all":
        return enabled
    if mode == "default":
        target = by_id.get(room.get("default_bot_id") or "")
        if target:
            return [target]
        return enabled[:1]
    return []


def is_discussion_turn(room: dict, members: list[dict], text: str) -> bool:
    """True when this message starts an intentional two-pass group discussion."""
    if room.get("kind") != "group":
        return False
    enabled = [b for b in members if b.get("enabled", True)]
    if len(enabled) < 2:
        return False
    mentioned, all_used = extract_mentions(text, enabled)
    if mentioned:
        return False
    return all_used or (room.get("auto_mode") or "none") == "discuss"


def build_prompt(*, room: dict, members: list[dict], bot: dict, user_name: str,
                 history: list[dict]) -> tuple[str, str, list[dict]]:
    """Return (system prompt, transcript prompt, structured messages)."""
    others = [b["name"] for b in members if b["id"] != bot["id"] and b.get("enabled", True)]
    if room["kind"] == "group":
        lines = [
            f"你現在在 MuseHub 的群組聊天室「{room.get('name') or '未命名群組'}」裡，",
            f"你的身分是「{bot['name']}」。",
            f"群組成員：{user_name}（使用者）、" + "、".join(
                b["name"] for b in members if b.get("enabled", True)) + "。",
            f"其他人：{'、'.join(others) if others else '沒有'}。",
            "規則是：只以你自己的身分發言，不要代替別人說話，也不要假裝是使用者；",
            f"只輸出你要說的話，不要加上「{bot['name']}:」這種前綴；",
            "用繁體中文，針對最後一則訊息回應，長度精簡（除非被要求詳細說明）。",
            "這裡可能是多輪群組討論：請結合完整的對話上下文，針對其他成員剛才的觀點接續、補充或提出不同意見；",
            "不要重複自己上一輪說過的話，也不要只是換句話說重述別人的內容。",
        ]
        header = "\n".join(lines)
    else:
        header = (
            f"你現在在 MuseHub 與「{user_name}」的私人對話中，你的身分是「{bot['name']}」。\n"
            "用繁體中文回覆；只輸出你的回覆內容，不要加上自己的名字前綴。")
    if (bot.get("system_prompt") or "").strip():
        header += "\n\n你的角色設定：\n" + bot["system_prompt"].strip()

    body_lines = []
    structured: list[dict] = []
    own_id = bot["id"]
    own_prior = False
    last_sender_type = ""
    for m in history:
        if m["sender_type"] == "user":
            label = user_name
            role = "user"
        elif m["sender_type"] == "bot":
            label = m["sender_name"] or "AI"
            # Only this bot's own messages are its previous turns. Other bots'
            # words are the room speaking to it, not something it said, so the
            # model must not treat them as its own assistant history.
            if (m.get("bot_id") or "") == own_id:
                role = "assistant"
                own_prior = True
            else:
                role = "user"
        else:
            continue
        text = (m["text"] or "").strip()
        atts = m.get("attachments") or []
        labels = []
        for a in atts:
            name = a.get("name") or a.get("filename") or "附件"
            tag = "附帶圖片" if (a.get("kind") == "image") else "附帶檔案"
            labels.append(f"[{tag}: {name}]")
        note = (" " + " ".join(labels)) if labels else ""
        if not text and not note:
            continue
        base = text if text else "（附件）"
        line = f"[{label}]: {base}{note}"
        body_lines.append(line)
        structured.append({"role": role, "content": line})
        last_sender_type = m["sender_type"]

    body = "\n\n".join(body_lines) if body_lines else "（還沒有訊息）"
    tail = f"\n\n請以「{bot['name']}」的身分，回覆上面最後一則訊息。"
    # A previous turn by this bot followed by another bot's words means the
    # room is already mid-discussion and this is its next pass.
    if own_prior and last_sender_type == "bot" and room["kind"] == "group":
        tail += ("\n你剛才已經發言過，這一輪請針對其他成員的新觀點補充、修正或提出不同看法，"
                 "不要重複自己上一輪說過的話。")
    transcript = f"{header}\n\n以下是至今的對話，每行格式為 [發言者]: 內容\n{body}{tail}"
    return header, transcript, structured


class Hub:
    def __init__(self, db, settings: HubSettings, registry: ProviderRegistry,
                 bus: EventBus, security: Security, store: AttachmentStore | None = None):
        self.db = db
        self.settings = settings
        self.registry = registry
        self.bus = bus
        self.security = security
        self.store = store or AttachmentStore(settings.upload_dir)
        self._locks: dict[str, asyncio.Lock] = {}
        self._stop: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    # -- helpers -----------------------------------------------------------
    def _lock(self, room_id: str) -> asyncio.Lock:
        if room_id not in self._locks:
            self._locks[room_id] = asyncio.Lock()
        return self._locks[room_id]

    def _bot_with_secret(self, bot_id: str) -> dict | None:
        bot = self.db.get_bot(bot_id, with_secret=True)
        if not bot:
            return None
        bot["secret"] = self.security.decrypt(bot.get("secret_enc") or "")
        return bot

    def room_members(self, room_id: str, with_secret: bool = False) -> list[dict]:
        room = self.db.get_room(room_id)
        if not room:
            return []
        out = []
        for bid in room["member_ids"]:
            bot = (self._bot_with_secret(bid) if with_secret else self.db.get_bot(bid))
            if bot:
                if with_secret:
                    bot.pop("secret_enc", None)
                out.append(bot)
        return out

    def _publish_message(self, message: dict, event: str = "message.updated") -> None:
        self.bus.publish(event, {"message": message})

    def _set_bot_status(self, bot_id: str, status: str, detail: str) -> None:
        bot = self.db.update_bot(bot_id, status=status, status_detail=detail,
                                 last_checked_at=now_iso())
        if bot:
            self.bus.publish("bot.updated", {"bot": bot})

    def request_stop(self, room_id: str) -> int:
        self._stop.add(room_id)
        running = sum(1 for t in self._tasks if not t.done())
        return running

    def clear_stop(self, room_id: str) -> None:
        self._stop.discard(room_id)

    # -- attachments -------------------------------------------------------
    def full_attachments(self, atts: list[dict]) -> list[dict]:
        """Add the local path a provider needs to the public metadata."""
        out = []
        for a in atts or []:
            row = self.db.get_attachment(a.get("id") or "")
            if not row:
                continue
            item = public_attachment(row)
            try:
                item["path"] = str(self.store.resolve(row["path"]))
            except Exception:
                continue
            out.append(item)
        return out

    def _save_bot_attachment(self, data: bytes, filename: str, mime: str = "",
                             kind: str | None = None) -> dict | None:
        try:
            saved = self.store.save_bytes(data, filename, mime, origin="bot")
            row = self.db.add_attachment(
                att_id=saved["id"], kind=saved["kind"], filename=saved["filename"],
                mime=saved["mime"], size=saved["size"], path=saved["path"],
                sha256=saved.get("sha256") or "", origin="bot")
        except Exception:
            return None
        return public_attachment(row) if row else None

    # -- user message ------------------------------------------------------
    def add_user_message(self, room_id: str, text: str,
                         attachments: list[dict] | None = None) -> dict:
        msg = self.db.add_message(room_id=room_id, sender_type="user",
                                  sender_name=self.settings.user_name, text=text,
                                  attachments=attachments or [])
        self._publish_message(msg, "message.created")
        room = self.db.get_room(room_id)
        if room:
            self.bus.publish("room.updated", {"room": room})
        return msg

    def start_turn(self, room_id: str, user_msg: dict) -> asyncio.Task:
        self.clear_stop(room_id)
        task = asyncio.create_task(self._run_turn(room_id, user_msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run_turn(self, room_id: str, user_msg: dict) -> None:
        try:
            async with self._lock(room_id):
                room = self.db.get_room(room_id)
                if not room:
                    return
                members = self.room_members(room_id)
                responders = plan_responders(room, members, user_msg["text"])
                limit = self.settings.max_bot_replies_per_turn
                if is_discussion_turn(room, members, user_msg["text"]):
                    # A two-pass discussion is intentional; let the second pass
                    # through even when HUB_MAX_REPLIES is set low.
                    limit = max(limit, len(responders))
                responders = responders[:limit]
                members_with_secret = {b["id"]: b for b in self.room_members(room_id, with_secret=True)}
                for bot in responders:
                    if room_id in self._stop:
                        break
                    await self._reply_once(room, bot, members, members_with_secret, user_msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Without this the exception died with the task and the room just
            # looked "stuck"; the log now names the room and the message.
            log.exception("turn failed: room=%s user_message=%s", room_id, user_msg.get("id"))
        finally:
            self.bus.publish("turn.done", {"room_id": room_id,
                                           "user_message_id": user_msg["id"]})

    def reply_watchdog_seconds(self) -> float:
        """Hard ceiling for one bot reply, so a stuck provider cannot hold the
        room lock forever (that is what froze the chat in v1.3.0)."""
        configured = float(getattr(self.settings, "reply_watchdog_seconds", 0) or 0)
        if configured > 0:
            return configured
        return max(self.settings.muse_reply_timeout, self.settings.api_timeout) + 60

    async def _reply_once(self, room: dict, bot: dict, members: list[dict],
                          with_secret: dict, user_msg: dict) -> None:
        bot_full = with_secret.get(bot["id"])
        if not bot_full:
            return
        handle = self.db.add_message(room_id=room["id"], sender_type="bot",
                                     sender_name=bot["name"], bot_id=bot["id"],
                                     status="thinking", reply_to_id=user_msg["id"])
        self._publish_message(handle, "message.created")
        self.bus.publish("typing", {"room_id": room["id"], "bot_id": bot["id"],
                                    "name": bot["name"], "state": "thinking"})

        async def on_status(status: str, detail: str) -> None:
            self._set_bot_status(bot["id"], status, detail)

        sent_session = self.db.get_bot_session(bot["id"], room["id"])

        async def save_session(sid: str) -> None:
            self.db.set_bot_session(bot["id"], room["id"], sid)

        history = self.db.transcript(room["id"], limit=self.settings.history_limit)
        _system, transcript, structured = build_prompt(
            room=room, members=members, bot=bot, user_name=self.settings.user_name,
            history=history)
        async def add_attachment(*, data: bytes, filename: str, mime: str = "",
                                 kind: str | None = None) -> dict | None:
            public = await asyncio.to_thread(
                self._save_bot_attachment, data, filename, mime, kind)
            if not public:
                return None
            current = self.db.get_message(handle["id"])
            atts = list((current or {}).get("attachments") or [])
            if not any(a.get("id") == public["id"] for a in atts):
                atts.append(public)
            updated = self.db.update_message(handle["id"], attachments=atts)
            if updated:
                self._publish_message(updated)
            return public

        ctx = ReplyContext(bot=bot_full, room=room, user_name=self.settings.user_name,
                           system_prompt=_system, transcript=transcript,
                           messages=structured, session_id=sent_session,
                           save_session=save_session,
                           cancel_check=lambda: room["id"] in self._stop,
                           on_status=on_status,
                           attachments=self.full_attachments(
                               user_msg.get("attachments") or []),
                           add_attachment=add_attachment)

        text = ""
        last_flush = 0.0
        error: str | None = None
        error_kind = ""
        watchdog = self.reply_watchdog_seconds()

        async def pump() -> None:
            nonlocal text, last_flush
            provider = self.registry.get(bot_full)
            async for delta in provider.stream(ctx):
                text += delta
                now = time.monotonic()
                if now - last_flush > 0.35:
                    last_flush = now
                    updated = self.db.update_message(handle["id"], text=text, status="streaming")
                    if updated:
                        self._publish_message(updated)
            if not text.strip() and room["id"] not in self._stop:
                # A generated image with no caption is still a valid reply.
                current = self.db.get_message(handle["id"]) or {}
                if not current.get("attachments"):
                    raise ProviderError("沒有收到任何回覆內容。", kind="empty")

        try:
            # One reply may never run longer than the watchdog: a provider (or
            # the Muse tunnel) that stops answering must fail this message
            # instead of holding the room lock and freezing every later turn.
            await asyncio.wait_for(pump(), timeout=watchdog)
        except asyncio.CancelledError:
            self.db.update_message(handle["id"], status="cancelled", text=text)
            raise
        except (asyncio.TimeoutError, TimeoutError):
            error = f"回覆逾時：超過 {int(watchdog)} 秒仍未完成，已中止這次回覆。"
            error_kind = "timeout"
            log.warning("reply watchdog fired: room=%s bot=%s message=%s",
                        room["id"], bot["id"], handle["id"])
        except ProviderError as exc:
            error, error_kind = str(exc), exc.kind
            log.warning("reply failed: room=%s bot=%s message=%s kind=%s err=%s",
                        room["id"], bot["id"], handle["id"], error_kind, error)
        except Exception as exc:  # provider/network/muse errors
            from .muse.errors import MuseError
            if isinstance(exc, MuseError):
                error = str(exc)
                error_kind = exc.kind
                log.warning("reply failed: room=%s bot=%s message=%s kind=%s err=%s",
                            room["id"], bot["id"], handle["id"], error_kind, error)
            else:
                error = f"回覆失敗（{type(exc).__name__}）：{exc}"
                error_kind = "unknown"
                log.exception("reply crashed: room=%s bot=%s message=%s",
                              room["id"], bot["id"], handle["id"])
        finally:
            self.bus.publish("typing", {"room_id": room["id"], "bot_id": bot["id"],
                                        "name": bot["name"], "state": "idle"})

        if room["id"] in self._stop:
            final = self.db.update_message(handle["id"], status="cancelled", text=text)
        elif error:
            final = self.db.update_message(handle["id"], status="error", error=error,
                                           text=text, meta={"kind": error_kind})
            self._set_bot_status(bot["id"], "auth" if error_kind == "auth" else "error", error)
        else:
            final = self.db.update_message(handle["id"], status="done", text=text)
            if bot.get("status") != "ok" or bot.get("status_detail"):
                self._set_bot_status(bot["id"], "ok", "")
        if final:
            self._publish_message(final)
        room_now = self.db.get_room(room["id"])
        if room_now:
            self.bus.publish("room.updated", {"room": room_now})

    # -- test connection ---------------------------------------------------
    async def test_bot(self, bot_id: str) -> dict:
        bot = self._bot_with_secret(bot_id)
        if not bot:
            raise ValueError("bot not found")
        provider = self.registry.get(bot)
        try:
            result = await provider.test()
        except ProviderError as exc:
            self._set_bot_status(bot_id, "auth" if exc.kind == "auth" else "error", str(exc))
            raise
        except Exception as exc:
            from .muse.errors import MuseError
            if isinstance(exc, MuseError):
                self._set_bot_status(bot_id, exc.kind, str(exc))
            else:
                self._set_bot_status(bot_id, "error", f"{type(exc).__name__}: {exc}")
            raise
        info = result.get("info") or {}
        fields = {"status": "ok", "status_detail": "", "last_checked_at": now_iso()}
        if info.get("vm_id"):
            fields["vm_id"] = info["vm_id"]
        self.db.update_bot(bot_id, **fields)
        updated = self.db.get_bot(bot_id)
        if updated:
            self.bus.publish("bot.updated", {"bot": updated})
        return result
