"""Scheduled discussions（定時討論）.

A schedule is a stored prompt plus a timetable. When its time comes, the hub
sends that prompt into the room *as the user would* — ``Hub.add_user_message``
followed by ``Hub.start_turn`` — so ``@all``, ``auto_mode=discuss``, history,
attachments and the SSE broadcast behave exactly like a typed message. A
schedule must never grow its own path into the providers.

Two rules keep the timetable honest:

* **At most one run per slot.** ``Database.claim_schedule`` advances
  ``next_run_at`` with a guarded ``UPDATE`` before anything is dispatched, so a
  restart, a second process, or two ticks in a row cannot double-fire.
* **No stale burst.** A slot that was missed while the app was closed is only
  caught up inside the grace window (``HUB_SCHEDULE_GRACE`` minutes, default
  15); older ones are skipped and only their next slot is scheduled. Waking up
  in the evening must not replay the morning's 盤前 question five times.

Times are stored in UTC (``...Z``, like every other timestamp in the database)
and computed in the schedule's own timezone with a fixed UTC offset. Fixed
offsets on purpose: ``zoneinfo`` needs the ``tzdata`` package on Windows, which
would be one more thing to bundle into ``MuseHub.exe`` for no gain here — the
hub's users live in UTC+8/UTC+9 and no schedule is expected to fire across a
DST boundary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger("musehub.scheduler")

SCHEDULE_TYPES = ("daily", "weekdays", "weekly", "interval")
DEFAULT_TIMEZONE = "Asia/Shanghai"

#: Hours east of UTC. Unknown names are rejected (a typo must not silently
#: move every schedule by two hours).
TZ_OFFSET_HOURS = {
    "Asia/Shanghai": 8,
    "Asia/Taipei": 8,
    "Asia/Hong_Kong": 8,
    "Asia/Singapore": 8,
    "Asia/Tokyo": 9,
    "Asia/Seoul": 9,
    "UTC": 0,
}

WEEKDAY_NAMES = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}

#: Short, user-facing validation messages (≤ 45 characters each).
MSG_EMPTY_PROMPT = "請輸入定時內容"
MSG_BAD_TYPE = "不支援的重複方式"
MSG_BAD_TIME = "時間格式需為 HH:MM"
MSG_BAD_WEEKDAYS = "星期需為 1-7（週一為 1）"
MSG_NO_WEEKDAY = "請選擇至少一天"
MSG_BAD_INTERVAL = "間隔需為 1-1440 分鐘"
MSG_BAD_TIMEZONE = "不支援的時區"


class ScheduleError(RuntimeError):
    """A schedule cannot be dispatched right now (short message for the UI)."""


# -- time helpers -----------------------------------------------------------
def to_iso(moment: datetime) -> str:
    """UTC ISO-8601 in the same shape ``Database.now_iso`` writes."""
    return (moment.astimezone(timezone.utc).replace(microsecond=0)
            .isoformat().replace("+00:00", "Z"))


def parse_iso(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def tz_for(name: str | None) -> timezone:
    key = (name or DEFAULT_TIMEZONE).strip()
    hours = TZ_OFFSET_HOURS.get(key)
    if hours is None:
        raise ValueError(MSG_BAD_TIMEZONE)
    return timezone(timedelta(hours=hours))


def parse_hhmm(value) -> tuple[int, int]:
    text = (value or "").strip()
    match = re.fullmatch(r"([01]?\d|2[0-3])[:：]([0-5]\d)", text)
    if not match:
        raise ValueError(MSG_BAD_TIME)
    return int(match.group(1)), int(match.group(2))


def normalise_weekdays(value) -> list[int]:
    """Accept ``[1,3,5]``, ``"1,3,5"`` or the JSON text stored in the row."""
    if value is None:
        return []
    items = value
    if isinstance(items, str):
        text = items.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                items = json.loads(text)
            except ValueError as exc:
                raise ValueError(MSG_BAD_WEEKDAYS) from exc
        else:
            items = [part for part in re.split(r"[,\s]+", text) if part]
    out: list[int] = []
    for item in items:
        try:
            day = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(MSG_BAD_WEEKDAYS) from exc
        if not 1 <= day <= 7:
            raise ValueError(MSG_BAD_WEEKDAYS)
        if day not in out:
            out.append(day)
    return sorted(out)


def compute_next_run(*, schedule_type: str = "daily", time_hhmm: str = "09:00",
                     weekdays=(), interval_minutes: int = 60,
                     timezone_name: str | None = DEFAULT_TIMEZONE,
                     after: datetime | None = None) -> datetime:
    """First moment strictly after ``after`` that the rule matches (UTC)."""
    now = (after or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if schedule_type not in SCHEDULE_TYPES:
        raise ValueError(MSG_BAD_TYPE)
    if schedule_type == "interval":
        try:
            minutes = int(interval_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError(MSG_BAD_INTERVAL) from exc
        if not 1 <= minutes <= 1440:
            raise ValueError(MSG_BAD_INTERVAL)
        return now + timedelta(minutes=minutes)

    hour, minute = parse_hhmm(time_hhmm)
    tz = tz_for(timezone_name)
    days = normalise_weekdays(weekdays)
    if schedule_type == "weekly" and not days:
        raise ValueError(MSG_NO_WEEKDAY)

    local = now.astimezone(tz)
    for offset in range(0, 9):  # a weekly rule never needs more than 8 days
        day: date = (local + timedelta(days=offset)).date()
        iso_day = day.isoweekday()
        if schedule_type == "weekdays" and iso_day > 5:
            continue
        if schedule_type == "weekly" and iso_day not in days:
            continue
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    raise ValueError(MSG_BAD_TYPE)


def describe_schedule(schedule: dict) -> str:
    """One short human line: 每天 09:00 / 週一至週五 09:00 / 每 30 分鐘."""
    kind = schedule.get("schedule_type") or "daily"
    if kind == "interval":
        try:
            minutes = int(schedule.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes and minutes % 60 == 0:
            return f"每 {minutes // 60} 小時"
        return f"每 {minutes} 分鐘" if minutes else "間隔未設定"
    hhmm = (schedule.get("time_hhmm") or "09:00").strip()
    if kind == "weekdays":
        return f"週一至週五 {hhmm}"
    if kind == "weekly":
        try:
            days = normalise_weekdays(schedule.get("weekdays"))
        except ValueError:
            days = []
        if not days:
            return f"每週 {hhmm}"
        if days == [1, 2, 3, 4, 5]:
            return f"週一至週五 {hhmm}"
        return "每週" + "、".join(WEEKDAY_NAMES[d] for d in days) + f" {hhmm}"
    return f"每天 {hhmm}"


def build_schedule_fields(payload: dict, base: dict | None = None) -> dict:
    """Merge ``payload`` over ``base`` and validate; return column values.

    Raises :class:`ValueError` carrying a short user-facing message so the API
    can answer 400 without a traceback reaching the browser.
    """
    fields: dict = {
        "prompt": "",
        "name": "",
        "schedule_type": "daily",
        "time_hhmm": "09:00",
        "weekdays": [],
        "interval_minutes": 60,
        "timezone": DEFAULT_TIMEZONE,
        "enabled": True,
    }
    if base:
        for key in fields:
            if key in base:
                fields[key] = base[key]

    for key in ("prompt", "name", "schedule_type", "time_hhmm", "timezone"):
        if key in payload and payload[key] is not None:
            fields[key] = str(payload[key]).strip()
    if payload.get("weekdays") is not None:
        fields["weekdays"] = normalise_weekdays(payload["weekdays"])
    if payload.get("interval_minutes") is not None:
        try:
            fields["interval_minutes"] = int(payload["interval_minutes"])
        except (TypeError, ValueError) as exc:
            raise ValueError(MSG_BAD_INTERVAL) from exc
    if payload.get("enabled") is not None:
        fields["enabled"] = bool(payload["enabled"])

    fields["weekdays"] = normalise_weekdays(fields["weekdays"])
    fields["timezone"] = (fields["timezone"] or DEFAULT_TIMEZONE).strip()
    tz_for(fields["timezone"])  # raises for an unsupported name
    if not fields["prompt"]:
        raise ValueError(MSG_EMPTY_PROMPT)
    if len(fields["prompt"]) > 4000:
        raise ValueError("內容太長（上限 4000 字）")
    if fields["schedule_type"] not in SCHEDULE_TYPES:
        raise ValueError(MSG_BAD_TYPE)
    if fields["schedule_type"] == "interval":
        if not 1 <= int(fields["interval_minutes"]) <= 1440:
            raise ValueError(MSG_BAD_INTERVAL)
        # 間隔模式不看時間，但留著上一次的 HH:MM 以免切回每天時變成空白。
        fields["time_hhmm"] = fields.get("time_hhmm") or "09:00"
    else:
        parse_hhmm(fields["time_hhmm"])  # raises for a broken time
        if fields["schedule_type"] == "weekly" and not fields["weekdays"]:
            raise ValueError(MSG_NO_WEEKDAY)
    return fields


def short_error(message, limit: int = 40) -> str:
    text = re.sub(r"\s+", " ", str(message or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


# -- the loop ---------------------------------------------------------------
class Scheduler:
    """Checks the timetable every ``tick_seconds`` and dispatches due rows."""

    def __init__(self, db, hub, bus, settings, *, tick_seconds: float | None = None):
        self.db = db
        self.hub = hub
        self.bus = bus
        self.settings = settings
        configured = tick_seconds if tick_seconds is not None else \
            getattr(settings, "schedule_tick_seconds", 20.0)
        self.tick_seconds = max(0.05, float(configured or 20.0))
        self._task: asyncio.Task | None = None
        self._watchers: set[asyncio.Task] = set()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> asyncio.Task:
        if self._task is not None and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self._loop(), name="musehub-scheduler")
        return self._task

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        watchers = list(self._watchers)
        for task in watchers:
            task.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        self._watchers.clear()

    async def _loop(self) -> None:
        log.info("定時討論排程啟動：每 %.1f 秒檢查一次", self.tick_seconds)
        try:
            while True:
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:  # a bad row must not stop every other row
                    log.exception("定時討論檢查失敗")
                await asyncio.sleep(self.tick_seconds)
        finally:
            log.info("定時討論排程停止")

    # -- one pass ----------------------------------------------------------
    async def tick(self) -> list[str]:
        """Dispatch every due schedule once; return the ids that went out."""
        now = datetime.now(timezone.utc)
        now_text = to_iso(now)
        fired: list[str] = []
        for row in self.db.due_schedules(now_text):
            try:
                upcoming = to_iso(self.next_run_for(row, after=now))
            except ValueError as exc:
                # Broken row (hand-edited database): stop it, do not retry forever.
                self.db.update_schedule(row["id"], enabled=False, last_status="error",
                                        last_error=short_error(exc))
                self._changed(row["room_id"])
                continue
            if not self.db.claim_schedule(row["id"], row.get("next_run_at"), upcoming, now_text):
                continue  # another loop (or a restart) has this slot already
            if self._missed(row, now):
                self.db.finish_schedule(row["id"], "skipped", "錯過排定時間")
                log.info("定時討論略過（超過補跑時間）：%s %s", row["id"],
                         row.get("next_run_at"))
                self._changed(row["room_id"])
                continue
            try:
                message, turn = self.dispatch(row)
            except ScheduleError as exc:
                self.db.finish_schedule(row["id"], "error", short_error(exc))
                log.warning("定時討論無法送出：%s %s", row["id"], exc)
                self._changed(row["room_id"])
                continue
            self._watch(row, message, turn)
            fired.append(row["id"])
            log.info("定時討論已送出：%s room=%s message=%s", row["id"],
                     row["room_id"], message["id"])
        return fired

    def next_run_for(self, row: dict, *, after: datetime | None = None) -> datetime:
        return compute_next_run(
            schedule_type=row.get("schedule_type") or "daily",
            time_hhmm=row.get("time_hhmm") or "09:00",
            weekdays=row.get("weekdays") or (),
            interval_minutes=row.get("interval_minutes") or 60,
            timezone_name=row.get("timezone") or DEFAULT_TIMEZONE,
            after=after,
        )

    def _missed(self, row: dict, now: datetime) -> bool:
        due_at = parse_iso(row.get("next_run_at"))
        if due_at is None:
            return False
        grace = float(getattr(self.settings, "schedule_grace_minutes", 15) or 0)
        return (now - due_at) > timedelta(minutes=max(0.0, grace))

    # -- dispatch ----------------------------------------------------------
    def dispatch(self, schedule: dict) -> tuple[dict, asyncio.Task]:
        """Send the prompt as a user message and run the normal turn."""
        room_id = schedule.get("room_id") or ""
        room = self.db.get_room(room_id)
        if not room:
            raise ScheduleError("聊天室不存在")
        if not room.get("member_ids"):
            raise ScheduleError("聊天室沒有成員")
        text = (schedule.get("prompt") or "").strip()
        if not text:
            raise ScheduleError(MSG_EMPTY_PROMPT)
        message = self.hub.add_user_message(room_id, text, [])
        turn = self.hub.start_turn(room_id, message)
        return message, turn

    def run_now(self, schedule_id: str) -> dict:
        """立即執行一次（不動下次時間、不計入次數）."""
        schedule = self.db.get_schedule(schedule_id)
        if not schedule:
            raise LookupError("找不到定時討論")
        message, turn = self.dispatch(schedule)
        self.db.update_schedule(schedule_id, last_status="running", last_error="",
                                last_run_at=to_iso(datetime.now(timezone.utc)))
        self._watch(schedule, message, turn)
        self._changed(schedule["room_id"])
        return message

    def _watch(self, schedule: dict, message: dict, turn: asyncio.Task) -> None:
        task = asyncio.create_task(self._follow(schedule, message, turn),
                                   name=f"musehub-schedule-{schedule['id']}")
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)

    async def _follow(self, schedule: dict, message: dict, turn: asyncio.Task) -> None:
        """Record how the turn ended (ok / error) once the replies are in."""
        try:
            await turn
        except asyncio.CancelledError:
            raise
        except Exception:  # Hub swallows its own errors; this is belt and braces
            log.exception("定時討論的回覆流程失敗：%s", schedule["id"])
        try:
            status, error = self._outcome(schedule["room_id"], message["id"])
            self.db.finish_schedule(schedule["id"], status, error)
        except Exception:
            log.exception("無法寫回定時討論結果：%s", schedule["id"])
        self._changed(schedule["room_id"])

    def _outcome(self, room_id: str, after_id: int) -> tuple[str, str]:
        replies = [m for m in self.db.list_messages(room_id, after_id=after_id, limit=100)
                   if m["sender_type"] == "bot"]
        if not replies:
            return "error", "沒有成員回覆（請在內容用 @all）"
        for reply in replies:
            if reply["status"] == "error":
                return "error", short_error(reply.get("error") or "回覆失敗")
        return "ok", ""

    def _changed(self, room_id: str) -> None:
        try:
            self.bus.publish("schedules.changed", {"room_id": room_id})
        except Exception:  # a broken bus must not break the timetable
            log.debug("schedules.changed publish failed", exc_info=True)
