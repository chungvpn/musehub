"""SQLite storage for MuseHub (bots, rooms, messages, Muse session mapping)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from .scheduler import (DEFAULT_TIMEZONE, describe_schedule, is_expired,
                        normalise_weekdays)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '🤖',
    color TEXT NOT NULL DEFAULT '#6C8CFF',
    kind TEXT NOT NULL DEFAULT 'muse',
    model TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    secret_enc TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unconfigured',
    status_detail TEXT NOT NULL DEFAULT '',
    account_label TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT,
    node_id TEXT NOT NULL,
    vm_id TEXT NOT NULL DEFAULT '',
    muse_session_mode TEXT NOT NULL DEFAULT 'per_room',
    sort INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'direct',
    name TEXT NOT NULL DEFAULT '',
    auto_mode TEXT NOT NULL DEFAULT 'none',
    default_bot_id TEXT NOT NULL DEFAULT '',
    last_read_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_members (
    room_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (room_id, bot_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    sender_type TEXT NOT NULL DEFAULT 'user',
    bot_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'done',
    error TEXT NOT NULL DEFAULT '',
    reply_to_id INTEGER,
    meta TEXT NOT NULL DEFAULT '{}',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(room_id, id);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'file',
    filename TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL DEFAULT 0,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_sessions (
    bot_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, room_id)
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    schedule_type TEXT NOT NULL DEFAULT 'daily',
    time_hhmm TEXT NOT NULL DEFAULT '09:00',
    weekdays TEXT NOT NULL DEFAULT '[]',
    interval_minutes INTEGER NOT NULL DEFAULT 60,
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    window_start_hhmm TEXT,
    window_end_hhmm TEXT,
    start_date TEXT,
    end_date TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    next_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_tasks(enabled, next_run_at);
CREATE INDEX IF NOT EXISTS idx_scheduled_room ON scheduled_tasks(room_id);
"""

BOT_KINDS = ("muse", "openai", "gemini", "demo")
AUTO_MODES = ("none", "default", "all", "discuss")

DEFAULT_MUSE_SLOTS = [
    ("Muse 01", "🪐", "#7C6CFF"),
    ("Muse 02", "🌙", "#4FB0FF"),
    ("Muse 03", "🔥", "#FF7A59"),
    ("Muse 04", "🌿", "#3ECF8E"),
    ("Muse 05", "⚡", "#FFC53D"),
    ("Muse 06", "🎧", "#FF5FA2"),
    ("Muse 07", "🧠", "#9B8CFF"),
    ("Muse 08", "🚀", "#28C2C2"),
    ("Muse 09", "🍀", "#7ED957"),
    ("Muse 10", "🛰️", "#B28DFF"),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Database:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._migrate()
        self.seed_muse_slots()
        self.recover_incomplete()

    def _migrate(self) -> None:
        """Add columns introduced after 1.2.x without touching existing rows."""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(messages)")}
        if "attachments_json" not in cols:
            self._conn.execute(
                "ALTER TABLE messages ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'")
        # 1.4.5：定時討論多了「有效區間」（每日時段／日期區間），全部可為 NULL，
        # 舊資料庫留空就是「不限」，行為跟 1.4.4 完全一樣。
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(scheduled_tasks)")}
        for column in ("window_start_hhmm", "window_end_hhmm", "start_date", "end_date"):
            if column not in cols:
                self._conn.execute(f"ALTER TABLE scheduled_tasks ADD COLUMN {column} TEXT")
        # 1.4.9：記住每個 Muse 槽位登入用的 Email／帳號，方便辨識是哪個帳號
        # （純顯示用，不是密鑰）。舊資料庫沒有這個欄位就補上，預設空字串。
        bot_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(bots)")}
        if "account_label" not in bot_cols:
            self._conn.execute(
                "ALTER TABLE bots ADD COLUMN account_label TEXT NOT NULL DEFAULT ''")
        # Indexes for the attachment table are cheap and idempotent.
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_attachments_kind"
                           " ON attachments(kind)")

    def recover_incomplete(self) -> None:
        """After a restart, no reply is still running: mark them interrupted."""
        self._write(
            "UPDATE messages SET status = 'error', error = ?, updated_at = ?"
            " WHERE status IN ('thinking','streaming')",
            ("伺服器重新啟動，回覆中斷；請重新送出訊息。", now_iso()))

    # -- plumbing ----------------------------------------------------------
    def _query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(args)).fetchall()

    def _one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self._query(sql, args)
        return rows[0] if rows else None

    def _write(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            return cur.rowcount if cur.rowcount is not None else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- bots --------------------------------------------------------------
    def seed_muse_slots(self) -> None:
        if self._one("SELECT id FROM bots LIMIT 1"):
            return
        ts = now_iso()
        for i, (name, emoji, color) in enumerate(DEFAULT_MUSE_SLOTS):
            self._write(
                "INSERT INTO bots (id, name, emoji, color, kind, secret_enc, node_id, sort,"
                " created_at, status, status_detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, name, emoji, color, "muse", "",
                 uuid.uuid4().hex[:16], i, ts, "unconfigured", "尚未貼上 Cookie"),
            )

    @staticmethod
    def _bot(row: sqlite3.Row) -> dict:
        b = dict(row)
        b["enabled"] = bool(b["enabled"])
        b["has_secret"] = bool(b.get("secret_enc"))
        b.pop("secret_enc", None)
        b.pop("node_id", None)
        return b

    def list_bots(self) -> list[dict]:
        rows = self._query("SELECT * FROM bots ORDER BY sort, created_at")
        return [self._bot(r) for r in rows]

    def get_bot(self, bot_id: str, with_secret: bool = False) -> dict | None:
        row = self._one("SELECT * FROM bots WHERE id = ?", (bot_id,))
        if not row:
            return None
        b = dict(row) if with_secret else self._bot(row)
        return b

    def create_bot(self, *, name: str, emoji: str = "🤖", color: str = "#6C8CFF",
                   kind: str = "muse", model: str = "", base_url: str = "",
                   system_prompt: str = "", secret_enc: str = "",
                   enabled: bool = True, status: str = "unconfigured",
                   status_detail: str = "尚未設定", muse_session_mode: str = "per_room",
                   account_label: str = "") -> dict:
        bot_id = uuid.uuid4().hex
        sort_row = self._one("SELECT COALESCE(MAX(sort), -1) + 1 AS n FROM bots")
        self._write(
            "INSERT INTO bots (id, name, emoji, color, kind, model, base_url, system_prompt,"
            " secret_enc, enabled, status, status_detail, account_label, node_id,"
            " muse_session_mode, sort, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot_id, name, emoji, color, kind, model, base_url, system_prompt, secret_enc,
             1 if enabled else 0, status, status_detail, account_label or "",
             uuid.uuid4().hex[:16], muse_session_mode,
             sort_row["n"] if sort_row else 0, now_iso()),
        )
        return self.get_bot(bot_id)  # type: ignore[return-value]

    def update_bot(self, bot_id: str, **fields) -> dict | None:
        allowed = {"name", "emoji", "color", "kind", "model", "base_url", "system_prompt",
                   "enabled", "status", "status_detail", "secret_enc", "last_checked_at",
                   "vm_id", "muse_session_mode", "account_label"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "enabled":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return self.get_bot(bot_id)
        args.append(bot_id)
        self._write(f"UPDATE bots SET {', '.join(sets)} WHERE id = ?", args)
        return self.get_bot(bot_id)

    def delete_bot(self, bot_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
            self._conn.execute("DELETE FROM room_members WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM bot_sessions WHERE bot_id = ?", (bot_id,))
            self._conn.execute(
                "UPDATE rooms SET default_bot_id = '' WHERE default_bot_id = ?", (bot_id,))

    # -- rooms -------------------------------------------------------------
    def _room(self, row: sqlite3.Row) -> dict:
        room = dict(row)
        members = self._query(
            "SELECT bot_id, position FROM room_members WHERE room_id = ? ORDER BY position",
            (room["id"],))
        room["member_ids"] = [m["bot_id"] for m in members]
        bots = []
        for m in members:
            row = self._one("SELECT * FROM bots WHERE id = ?", (m["bot_id"],))
            if row:
                bots.append(self._bot(row))
        room["members"] = bots
        last = self._one(
            "SELECT id, sender_type, sender_name, text, status, attachments_json,"
            " created_at FROM messages"
            " WHERE room_id = ? ORDER BY id DESC LIMIT 1", (room["id"],))
        room["last_message"] = self._message(last) if last else None
        unread = self._one(
            "SELECT COUNT(*) AS n FROM messages WHERE room_id = ? AND id > ?"
            " AND sender_type != 'user' AND status IN ('done','error')",
            (room["id"], room["last_read_id"]))
        room["unread"] = int(unread["n"]) if unread else 0
        return room

    def list_rooms(self) -> list[dict]:
        rows = self._query(
            "SELECT r.*, (SELECT MAX(id) FROM messages m WHERE m.room_id = r.id) AS last_id"
            " FROM rooms r ORDER BY COALESCE(last_id, 0) DESC, r.created_at DESC")
        return [self._room(r) for r in rows]

    def get_room(self, room_id: str) -> dict | None:
        row = self._one("SELECT * FROM rooms WHERE id = ?", (room_id,))
        return self._room(row) if row else None

    def create_room(self, *, kind: str, name: str, member_ids: list[str],
                    auto_mode: str = "none", default_bot_id: str = "",
                    room_id: str | None = None) -> dict:
        if kind not in ("direct", "group"):
            raise ValueError("kind must be direct or group")
        if auto_mode not in AUTO_MODES:
            raise ValueError("auto_mode must be none, default, all or discuss")
        rid = room_id or uuid.uuid4().hex
        ts = now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO rooms (id, kind, name, auto_mode, default_bot_id, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (rid, kind, name, auto_mode, default_bot_id, ts, ts))
            for pos, bot_id in enumerate(member_ids):
                self._conn.execute(
                    "INSERT OR REPLACE INTO room_members (room_id, bot_id, position) VALUES (?,?,?)",
                    (rid, bot_id, pos))
        return self.get_room(rid)  # type: ignore[return-value]

    def update_room(self, room_id: str, *, name: str | None = None,
                    auto_mode: str | None = None, default_bot_id: str | None = None,
                    member_ids: list[str] | None = None) -> dict | None:
        sets, args = ["updated_at = ?"], [now_iso()]
        if name is not None:
            sets.append("name = ?")
            args.append(name)
        if auto_mode is not None:
            if auto_mode not in AUTO_MODES:
                raise ValueError("bad auto_mode")
            sets.append("auto_mode = ?")
            args.append(auto_mode)
        if default_bot_id is not None:
            sets.append("default_bot_id = ?")
            args.append(default_bot_id)
        args.append(room_id)
        with self._lock:
            self._conn.execute(f"UPDATE rooms SET {', '.join(sets)} WHERE id = ?", tuple(args))
            if member_ids is not None:
                self._conn.execute("DELETE FROM room_members WHERE room_id = ?", (room_id,))
                for pos, bot_id in enumerate(member_ids):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO room_members (room_id, bot_id, position)"
                        " VALUES (?,?,?)", (room_id, bot_id, pos))
        return self.get_room(room_id)

    def delete_room(self, room_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
            self._conn.execute("DELETE FROM room_members WHERE room_id = ?", (room_id,))
            self._conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            self._conn.execute("DELETE FROM bot_sessions WHERE room_id = ?", (room_id,))
            # 聊天室没了，定時討論也一起收掉：留著只会在每次 tick 回「聊天室不存在」。
            self._conn.execute("DELETE FROM scheduled_tasks WHERE room_id = ?", (room_id,))

    def mark_read(self, room_id: str, message_id: int | None = None) -> None:
        row = self._one("SELECT MAX(id) AS m FROM messages WHERE room_id = ?", (room_id,))
        target = message_id or (row["m"] if row and row["m"] else 0)
        self._write("UPDATE rooms SET last_read_id = MAX(last_read_id, ?) WHERE id = ?",
                    (target, room_id))

    def find_direct_room(self, bot_id: str) -> dict | None:
        row = self._one(
            "SELECT r.* FROM rooms r JOIN room_members m ON m.room_id = r.id"
            " WHERE r.kind = 'direct' AND m.bot_id = ? LIMIT 1", (bot_id,))
        return self._room(row) if row else None

    # -- attachments --------------------------------------------------------
    def add_attachment(self, *, att_id: str, kind: str, filename: str, mime: str,
                       size: int, path: str, sha256: str = "",
                       origin: str = "user") -> dict:
        self._write(
            "INSERT INTO attachments (id, kind, filename, mime, size, path, sha256, origin,"
            " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (att_id, kind, filename, mime, int(size), path, sha256, origin, now_iso()))
        return self.get_attachment(att_id)  # type: ignore[return-value]

    def get_attachment(self, att_id: str) -> dict | None:
        row = self._one("SELECT * FROM attachments WHERE id = ?", (att_id,))
        return dict(row) if row else None

    def list_attachments(self, ids: Iterable[str]) -> list[dict]:
        out = []
        for att_id in dict.fromkeys(ids):
            row = self.get_attachment(att_id)
            if row:
                out.append(row)
        return out

    # -- messages ----------------------------------------------------------
    @staticmethod
    def _message(row: sqlite3.Row) -> dict:
        m = dict(row)
        try:
            m["meta"] = json.loads(m.get("meta") or "{}")
        except ValueError:
            m["meta"] = {}
        try:
            m["attachments"] = json.loads(m.get("attachments_json") or "[]")
        except ValueError:
            m["attachments"] = []
        m.pop("attachments_json", None)
        return m

    def add_message(self, *, room_id: str, sender_type: str, sender_name: str,
                    text: str = "", bot_id: str = "", status: str = "done",
                    error: str = "", reply_to_id: int | None = None,
                    meta: dict | None = None,
                    attachments: list[dict] | None = None) -> dict:
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (room_id, sender_type, bot_id, sender_name, text, status,"
                " error, reply_to_id, meta, attachments_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (room_id, sender_type, bot_id, sender_name, text, status, error, reply_to_id,
                 json.dumps(meta or {}, ensure_ascii=False),
                 json.dumps(attachments or [], ensure_ascii=False), ts, ts))
            mid = int(cur.lastrowid or 0)
            self._conn.execute("UPDATE rooms SET updated_at = ? WHERE id = ?", (ts, room_id))
            if sender_type == "user":
                self._conn.execute(
                    "UPDATE rooms SET last_read_id = MAX(last_read_id, ?) WHERE id = ?",
                    (mid, room_id))
        return self.get_message(mid)  # type: ignore[return-value]

    def update_message(self, message_id: int, **fields) -> dict | None:
        allowed = {"text", "status", "error", "meta", "sender_name", "attachments"}
        sets, args = ["updated_at = ?"], [now_iso()]
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "meta" and isinstance(value, dict):
                value = json.dumps(value, ensure_ascii=False)
            elif key == "attachments":
                key = "attachments_json"
                value = json.dumps(value or [], ensure_ascii=False)
            sets.append(f"{key} = ?")
            args.append(value)
        args.append(message_id)
        self._write(f"UPDATE messages SET {', '.join(sets)} WHERE id = ?", args)
        return self.get_message(message_id)

    def get_message(self, message_id: int) -> dict | None:
        row = self._one("SELECT * FROM messages WHERE id = ?", (message_id,))
        return self._message(row) if row else None

    def list_messages(self, room_id: str, *, limit: int = 60, before_id: int | None = None,
                      after_id: int | None = None) -> list[dict]:
        limit = max(1, min(limit, 300))
        if after_id is not None:
            rows = self._query(
                "SELECT * FROM messages WHERE room_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (room_id, after_id, limit))
        elif before_id is not None:
            rows = self._query(
                "SELECT * FROM messages WHERE room_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (room_id, before_id, limit))
            rows = list(reversed(rows))
        else:
            rows = self._query(
                "SELECT * FROM messages WHERE room_id = ? ORDER BY id DESC LIMIT ?",
                (room_id, limit))
            rows = list(reversed(rows))
        return [self._message(row) for row in rows]

    def transcript(self, room_id: str, limit: int = 40) -> list[dict]:
        rows = self.list_messages(room_id, limit=limit)
        return [m for m in rows if m["sender_type"] in ("user", "bot")
                and m["status"] in ("done", "error", "streaming")
                and (m["text"].strip() or m.get("attachments"))]

    # -- muse sessions -----------------------------------------------------
    def get_bot_session(self, bot_id: str, room_id: str) -> str | None:
        row = self._one("SELECT session_id FROM bot_sessions WHERE bot_id = ? AND room_id = ?",
                        (bot_id, room_id))
        return row["session_id"] if row else None

    def set_bot_session(self, bot_id: str, room_id: str, session_id: str) -> None:
        self._write(
            "INSERT OR REPLACE INTO bot_sessions (bot_id, room_id, session_id, created_at)"
            " VALUES (?,?,?,?)", (bot_id, room_id, session_id, now_iso()))

    # -- kv ----------------------------------------------------------------
    def get_kv(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self._write("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, value))

    # -- scheduled discussions (定時討論) -----------------------------------
    @staticmethod
    def _schedule(row: sqlite3.Row) -> dict:
        s = dict(row)
        s["enabled"] = bool(s["enabled"])
        try:
            s["weekdays"] = normalise_weekdays(s.get("weekdays") or "[]")
        except ValueError:
            s["weekdays"] = []
        s["interval_minutes"] = int(s.get("interval_minutes") or 0)
        s["run_count"] = int(s.get("run_count") or 0)
        for key in ("window_start_hhmm", "window_end_hhmm", "start_date", "end_date"):
            s[key] = (s.get(key) or None)
        s["expired"] = is_expired(s)
        s["summary"] = describe_schedule(s)
        return s

    def list_schedules(self, room_id: str | None = None,
                       enabled_only: bool = False) -> list[dict]:
        where, args = [], []
        if room_id:
            where.append("room_id = ?")
            args.append(room_id)
        if enabled_only:
            where.append("enabled = 1")
        sql = "SELECT * FROM scheduled_tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY next_run_at IS NULL, next_run_at, created_at"
        return [self._schedule(r) for r in self._query(sql, args)]

    def get_schedule(self, schedule_id: str) -> dict | None:
        row = self._one("SELECT * FROM scheduled_tasks WHERE id = ?", (schedule_id,))
        return self._schedule(row) if row else None

    def create_schedule(self, *, room_id: str, prompt: str, name: str = "",
                        schedule_type: str = "daily", time_hhmm: str = "09:00",
                        weekdays=(), interval_minutes: int = 60,
                        timezone_name: str = DEFAULT_TIMEZONE, enabled: bool = True,
                        next_run_at: str | None = None,
                        window_start_hhmm: str | None = None,
                        window_end_hhmm: str | None = None,
                        start_date: str | None = None,
                        end_date: str | None = None) -> dict:
        sid = uuid.uuid4().hex
        ts = now_iso()
        self._write(
            "INSERT INTO scheduled_tasks (id, room_id, name, prompt, schedule_type,"
            " time_hhmm, weekdays, interval_minutes, timezone, window_start_hhmm,"
            " window_end_hhmm, start_date, end_date, enabled, next_run_at,"
            " last_status, last_error, run_count, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, room_id, name, prompt, schedule_type, time_hhmm,
             json.dumps(normalise_weekdays(weekdays)), int(interval_minutes),
             timezone_name, window_start_hhmm, window_end_hhmm, start_date, end_date,
             1 if enabled else 0,
             next_run_at if enabled else None, "", "", 0, ts, ts))
        return self.get_schedule(sid)  # type: ignore[return-value]

    def update_schedule(self, schedule_id: str, **fields) -> dict | None:
        allowed = {"prompt", "name", "schedule_type", "time_hhmm", "weekdays",
                   "interval_minutes", "timezone", "enabled", "next_run_at",
                   "last_run_at", "last_status", "last_error", "run_count",
                   "window_start_hhmm", "window_end_hhmm", "start_date", "end_date"}
        sets, args = ["updated_at = ?"], [now_iso()]
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "weekdays":
                value = json.dumps(normalise_weekdays(value))
            elif key == "enabled":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            args.append(value)
        args.append(schedule_id)
        self._write(f"UPDATE scheduled_tasks SET {', '.join(sets)} WHERE id = ?", args)
        return self.get_schedule(schedule_id)

    def delete_schedule(self, schedule_id: str) -> None:
        self._write("DELETE FROM scheduled_tasks WHERE id = ?", (schedule_id,))

    def due_schedules(self, now_text: str, limit: int = 20) -> list[dict]:
        rows = self._query(
            "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND next_run_at IS NOT NULL"
            " AND next_run_at <= ? ORDER BY next_run_at LIMIT ?", (now_text, limit))
        return [self._schedule(r) for r in rows]

    def claim_schedule(self, schedule_id: str, expected_next: str | None,
                       next_run_at: str | None, now_text: str) -> bool:
        """原子地搶下這一次執行；已經被別人推進時間就回 False。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE scheduled_tasks SET next_run_at = ?, last_run_at = ?,"
                " last_status = 'running', last_error = '', run_count = run_count + 1,"
                " updated_at = ? WHERE id = ? AND next_run_at IS ? AND enabled = 1",
                (next_run_at, now_text, now_text, schedule_id, expected_next))
            return (cur.rowcount or 0) == 1

    def finish_schedule(self, schedule_id: str, status: str, error: str = "") -> dict | None:
        self._write(
            "UPDATE scheduled_tasks SET last_status = ?, last_error = ?, updated_at = ?"
            " WHERE id = ?", (status, (error or "")[:200], now_iso(), schedule_id))
        return self.get_schedule(schedule_id)
