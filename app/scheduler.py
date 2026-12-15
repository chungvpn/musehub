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

A schedule may also carry an **optional valid window**: a time-of-day range
(``window_start_hhmm`` / ``window_end_hhmm``, which may run overnight, e.g.
21:30–04:00) and a date range (``start_date`` / ``end_date``, ``YYYY-MM-DD``).
Both are blank by default, which means "no restriction" and keeps every 1.4.4
row behaving exactly as before. Past ``end_date`` there is no next slot at all:
``compute_next_run`` returns ``None`` and the scheduler puts the row to rest
instead of firing forever.

``interval`` rows may also carry ``weekdays`` (1 = 週一 … 7 = 週日, the same
numbers ``weekly`` uses): 09:00–13:30 every 60 minutes on 上班日 only must go
Friday 13:00 → Monday 09:00, never onto the weekend. Empty/absent ``weekdays``
still means 每天 (every 1.4.5 row keeps its meaning). For an overnight window
the **day the window opens** decides: Friday 21:30–Saturday 04:00 is Friday's
session, Saturday 21:30 never opens. The wall-clock modes are untouched:
``daily``/``weekdays`` only use ``weekdays`` as inert stored data, and
``weekly`` already reads it, so the weekday filter is applied to ``interval``
rows alone.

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
from datetime import date, datetime, time, timedelta, timezone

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
MSG_BAD_DATE = "日期格式需為 YYYY-MM-DD"
MSG_BAD_DATE_ORDER = "結束日期不可早於開始日期"
MSG_BAD_WINDOW = "開始與結束時間不可相同"
MSG_TIME_OUTSIDE_WINDOW = "時間需在有效時段內"

#: A schedule that has an end date keeps at most this many days of look-ahead
#: when the daily window makes a day unusable; nothing legitimate needs more.
_DAY_SCAN_LIMIT = 8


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


def parse_date(value) -> date | None:
    """``"2026-12-15"`` → ``date``; blank → ``None``; anything else → error."""
    text = (value or "").strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if not match:
        raise ValueError(MSG_BAD_DATE)
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError as exc:  # 2026-02-30 and friends
        raise ValueError(MSG_BAD_DATE) from exc


def date_text(value: date | None) -> str | None:
    return value.isoformat() if value else None


def minutes_of(hhmm) -> int:
    hour, minute = parse_hhmm(hhmm)
    return hour * 60 + minute


def parse_window(window_start_hhmm=None, window_end_hhmm=None) -> tuple[int, int] | None:
    """Daily time window as ``(start_minute, end_minute)``.

    ``None`` means "any time of day". One blank side opens up to midnight, and
    ``start > end`` is a window that runs overnight (21:30–04:00).
    """
    start_text = (window_start_hhmm or "").strip()
    end_text = (window_end_hhmm or "").strip()
    if not start_text and not end_text:
        return None
    start = minutes_of(start_text) if start_text else 0
    end = minutes_of(end_text) if end_text else 24 * 60 - 1
    if start_text and end_text and start == end:
        raise ValueError(MSG_BAD_WINDOW)
    return start, end


def window_contains(window: tuple[int, int] | None, minute_of_day: int) -> bool:
    if window is None:
        return True
    start, end = window
    if start <= end:
        return start <= minute_of_day <= end
    return minute_of_day >= start or minute_of_day <= end  # overnight


def window_bounds(window: tuple[int, int], day: date, tz: timezone) -> tuple[datetime, datetime]:
    """The window that *opens* on ``day``: 09:00–13:30 today, or 21:30–04:00
    tomorrow morning for an overnight window."""
    start, end = window
    opens = datetime.combine(day, time(start // 60, start % 60), tzinfo=tz)
    end_day = day if start <= end else day + timedelta(days=1)
    closes = datetime.combine(end_day, time(end // 60, end % 60), tzinfo=tz) + \
        timedelta(seconds=59)
    return opens, closes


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
                     window_start_hhmm=None, window_end_hhmm=None,
                     start_date=None, end_date=None,
                     after: datetime | None = None) -> datetime | None:
    """First moment strictly after ``after`` that the rule matches (UTC).

    ``None`` means the schedule has no further slot — its ``end_date`` (or the
    end of its window on that date) has already passed. Everything else is
    unchanged from 1.4.4: a schedule without a window and without dates never
    returns ``None``.
    """
    now = (after or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if schedule_type not in SCHEDULE_TYPES:
        raise ValueError(MSG_BAD_TYPE)
    tz = tz_for(timezone_name)
    window = parse_window(window_start_hhmm, window_end_hhmm)
    first_day = parse_date(start_date)
    last_day = parse_date(end_date)
    if first_day and last_day and last_day < first_day:
        raise ValueError(MSG_BAD_DATE_ORDER)
    local = now.astimezone(tz)
    if last_day and local.date() > last_day:
        return None

    days = normalise_weekdays(weekdays)
    if schedule_type == "interval":
        try:
            minutes = int(interval_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError(MSG_BAD_INTERVAL) from exc
        if not 1 <= minutes <= 1440:
            raise ValueError(MSG_BAD_INTERVAL)
        return _next_interval_run(now, local, tz, minutes, window, first_day, last_day,
                                  days)

    hour, minute = parse_hhmm(time_hhmm)
    if schedule_type == "weekly" and not days:
        raise ValueError(MSG_NO_WEEKDAY)

    day = local.date()
    if first_day and first_day > day:
        day = first_day  # 開始日期還沒到：不要算出開始日期之前的時間
    for offset in range(0, _DAY_SCAN_LIMIT):
        candidate_day: date = day + timedelta(days=offset)
        if last_day and candidate_day > last_day:
            return None
        iso_day = candidate_day.isoweekday()
        if schedule_type == "weekdays" and iso_day > 5:
            continue
        if schedule_type == "weekly" and iso_day not in days:
            continue
        nominal = datetime.combine(candidate_day, time(hour, minute), tzinfo=tz)
        if window_contains(window, hour * 60 + minute):
            candidate = nominal
        else:
            # 時間不在時段內（只有手改資料庫才會發生）：改在當天時段開始時跑。
            assert window is not None
            candidate = window_bounds(window, candidate_day, tz)[0]
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    return None


def _next_interval_run(now: datetime, local: datetime, tz: timezone, minutes: int,
                       window: tuple[int, int] | None, first_day: date | None,
                       last_day: date | None, days: list[int] | None = None) -> datetime | None:
    """間隔模式：沒有時段就從現在起算；有時段就在每個時段內照間隔往前走。

    ``days`` 非空時只在那些星期跑（1＝週一）：週末整天跳過，下一個執行日照原來的
    時刻／時段開始。跨夜時段以「時段開始的那一天」判斷（週五 21:30–週六 04:00 屬於
    週五的場次）。
    """
    days = days or []
    if window is None:
        candidate = now + timedelta(minutes=minutes)
        candidate_local = candidate.astimezone(tz)
        if first_day and candidate_local.date() < first_day:
            candidate = datetime.combine(first_day, time(0, 0), tzinfo=tz)
            candidate = candidate.astimezone(timezone.utc)
        if days:
            # 沒有時段就沒有「時段開始」可以對齊：保留時刻，整天往後推到執行日。
            shifted = candidate.astimezone(tz)
            for _ in range(0, _DAY_SCAN_LIMIT + 7):
                if shifted.isoweekday() in days:
                    break
                shifted += timedelta(days=1)
            candidate = shifted.astimezone(timezone.utc)
        if last_day:
            closes = datetime.combine(last_day, time(23, 59, 59), tzinfo=tz)
            if candidate.astimezone(tz) > closes:
                return None
        return candidate

    day = local.date()
    if window[0] > window[1] and day > date.min:
        day -= timedelta(days=1)  # 跨夜時段：今天凌晨屬於昨晚開始的那一段
    if first_day and first_day > day:
        day = first_day
    for offset in range(0, 400):
        candidate_day = day + timedelta(days=offset)
        if last_day and candidate_day > last_day:
            return None
        if days and candidate_day.isoweekday() not in days:
            continue  # 不是執行日：這一天的場次（含跨夜到隔天凌晨）整個不跑
        opens, closes = window_bounds(window, candidate_day, tz)
        if closes <= local:
            continue  # 這一段時段已經結束
        if local < opens:
            candidate = opens  # 還沒開始：時段一開始就跑第一次
        else:
            elapsed = int((local - opens).total_seconds() // 60)
            steps = elapsed // minutes + 1
            candidate = opens + timedelta(minutes=steps * minutes)
        if candidate > closes:
            continue  # 這一段時段放不下下一步，等下一段
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    return None


def _short_date(value) -> str:
    """``2026-12-15`` → ``12/15``（不同年份才帶年份）."""
    try:
        parsed = parse_date(value)
    except ValueError:
        return str(value or "").strip()
    if not parsed:
        return ""
    if parsed.year == datetime.now(timezone.utc).year:
        return f"{parsed.month}/{parsed.day}"
    return f"{parsed.year}/{parsed.month}/{parsed.day}"


def describe_window(schedule: dict) -> str:
    """The optional restriction as one short parenthetical bit list."""
    bits: list[str] = []
    start = (schedule.get("window_start_hhmm") or "").strip()
    end = (schedule.get("window_end_hhmm") or "").strip()
    if start and end:
        bits.append(f"{start}–{end}")
    elif start:
        bits.append(f"{start} 後")
    elif end:
        bits.append(f"{end} 前")
    first_day = _short_date(schedule.get("start_date"))
    last_day = _short_date(schedule.get("end_date"))
    if first_day and last_day:
        bits.append(f"{first_day}–{last_day}")
    elif first_day:
        bits.append(f"{first_day} 起")
    elif last_day:
        bits.append(f"至 {last_day}")
    return "・".join(bits)


def describe_schedule(schedule: dict) -> str:
    """One short human line: 每天 09:00 / 每 30 分鐘（09:00–13:30）."""
    kind = schedule.get("schedule_type") or "daily"
    if kind == "interval":
        try:
            minutes = int(schedule.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if not minutes:
            base = "間隔未設定"
        elif minutes % 60 == 0:
            base = f"每 {minutes // 60} 小時"
        else:
            base = f"每 {minutes} 分鐘"
        try:
            days = normalise_weekdays(schedule.get("weekdays"))
        except ValueError:
            days = []
        if days == [1, 2, 3, 4, 5]:
            base = f"週一到週五 {base}"          # 上班日
        elif days:
            base = "每週" + "、".join(WEEKDAY_NAMES[d] for d in days) + f" {base}"
    else:
        hhmm = (schedule.get("time_hhmm") or "09:00").strip()
        if kind == "weekdays":
            base = f"週一至週五 {hhmm}"
        elif kind == "weekly":
            try:
                days = normalise_weekdays(schedule.get("weekdays"))
            except ValueError:
                days = []
            if not days:
                base = f"每週 {hhmm}"
            elif days == [1, 2, 3, 4, 5]:
                base = f"週一至週五 {hhmm}"
            else:
                base = "每週" + "、".join(WEEKDAY_NAMES[d] for d in days) + f" {hhmm}"
        else:
            base = f"每天 {hhmm}"
    window = describe_window(schedule)
    return f"{base}（{window}）" if window else base


def is_expired(schedule: dict, *, now: datetime | None = None) -> bool:
    """True once ``end_date`` is behind us — the UI shows 已結束, the row is off."""
    try:
        last_day = parse_date(schedule.get("end_date"))
        tz = tz_for(schedule.get("timezone"))
    except ValueError:
        return False
    if not last_day:
        return False
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    return today > last_day


def slot_is_allowed(schedule: dict, moment: datetime | None) -> bool:
    """Is ``moment`` itself inside the schedule's valid window, dates and days?

    Used when the timetable has no *next* slot left: the due one still gets to
    run only if it was a legitimate slot to begin with. A row whose end date is
    long gone must go quiet without firing once more — and a 上班日-only 間隔
    row must not fire its last slot on a Saturday.
    """
    if moment is None:
        return False
    try:
        tz = tz_for(schedule.get("timezone"))
        window = parse_window(schedule.get("window_start_hhmm"),
                             schedule.get("window_end_hhmm"))
        first_day = parse_date(schedule.get("start_date"))
        last_day = parse_date(schedule.get("end_date"))
        days = normalise_weekdays(schedule.get("weekdays"))
    except ValueError:
        return False
    local = moment.astimezone(tz)
    day = local.date()
    if first_day and day < first_day:
        return False
    if last_day and day > last_day:
        return False
    if not window_contains(window, local.hour * 60 + local.minute):
        return False
    # 只有「每隔幾分鐘」用 weekdays 當執行日；daily／weekdays 的 weekdays 只是
    # 舊資料（介面早期一律送週一到週五），不能突然讓它們只在上班日跑。
    if days and (schedule.get("schedule_type") or "daily") == "interval":
        session_day = day
        if window is not None and window[0] > window[1] and \
                local.hour * 60 + local.minute <= window[1]:
            session_day = day - timedelta(days=1)  # 凌晨那一段屬於前一天開的場次
        return session_day.isoweekday() in days
    return True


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
        "window_start_hhmm": "",
        "window_end_hhmm": "",
        "start_date": "",
        "end_date": "",
        "enabled": True,
    }
    if base:
        for key in fields:
            if key in base:
                fields[key] = base[key]

    for key in ("prompt", "name", "schedule_type", "time_hhmm", "timezone",
                "window_start_hhmm", "window_end_hhmm", "start_date", "end_date"):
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
    _validate_window(fields)
    return fields


def _validate_window(fields: dict) -> None:
    """時段與日期區間都是選填；填了就要說得通。"""
    window = parse_window(fields.get("window_start_hhmm"), fields.get("window_end_hhmm"))
    first_day = parse_date(fields.get("start_date"))
    last_day = parse_date(fields.get("end_date"))
    if first_day and last_day and last_day < first_day:
        raise ValueError(MSG_BAD_DATE_ORDER)
    # 每天／週一到週五／每週指定日 有一個固定時間，它必須落在時段內，
    # 否則那條規則會變成「在時段裡挑一個離 09:00 最近的時間」，難解釋。
    if window is not None and fields.get("schedule_type") != "interval":
        if not window_contains(window, minutes_of(fields.get("time_hhmm") or "09:00")):
            raise ValueError(MSG_TIME_OUTSIDE_WINDOW)
    # 開始時間／結束時間可以只填一邊，也可以跨夜；空字串一律存成 NULL，
    # 有填的順手補成兩位數（9:05 → 09:05）。
    for key in ("window_start_hhmm", "window_end_hhmm"):
        text = (fields.get(key) or "").strip()
        if text:
            hour, minute = parse_hhmm(text)
            fields[key] = f"{hour:02d}:{minute:02d}"
        else:
            fields[key] = None
    for key, parsed in (("start_date", first_day), ("end_date", last_day)):
        fields[key] = date_text(parsed)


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
                upcoming = self.next_run_for(row, after=now)
            except ValueError as exc:
                # Broken row (hand-edited database): stop it, do not retry forever.
                self.db.update_schedule(row["id"], enabled=False, last_status="error",
                                        last_error=short_error(exc))
                self._changed(row["room_id"])
                continue
            upcoming_text = to_iso(upcoming) if upcoming else None
            # No further slot: this due slot is the schedule's last run — but only
            # if it was a lawful slot itself. A row whose end date is long past
            # must go quiet without firing once more.
            last_call = upcoming_text is None
            if last_call and not slot_is_allowed(row, parse_iso(row.get("next_run_at"))):
                self.db.update_schedule(row["id"], enabled=False, next_run_at=None,
                                        last_status="expired", last_error="")
                log.info("定時討論已過有效區間：%s %s", row["id"], row.get("next_run_at"))
                self._changed(row["room_id"])
                continue
            if not self.db.claim_schedule(row["id"], row.get("next_run_at"),
                                          upcoming_text, now_text):
                continue  # another loop (or a restart) has this slot already
            if self._missed(row, now):
                if last_call:
                    self.db.update_schedule(row["id"], enabled=False, next_run_at=None,
                                            last_status="expired", last_error="")
                else:
                    self.db.finish_schedule(row["id"], "skipped", "錯過排定時間")
                log.info("定時討論略過（超過補跑時間）：%s %s", row["id"],
                         row.get("next_run_at"))
                self._changed(row["room_id"])
                continue
            try:
                message, turn = self.dispatch(row)
            except ScheduleError as exc:
                self.db.finish_schedule(row["id"], "error", short_error(exc))
                if last_call:
                    self.db.update_schedule(row["id"], enabled=False, next_run_at=None)
                log.warning("定時討論無法送出：%s %s", row["id"], exc)
                self._changed(row["room_id"])
                continue
            if last_call:
                # 最後一次送出了：排程停下來，清單上以「已結束」留在原位。
                self.db.update_schedule(row["id"], enabled=False, next_run_at=None)
            self._watch(row, message, turn)
            fired.append(row["id"])
            log.info("定時討論已送出：%s room=%s message=%s", row["id"],
                     row["room_id"], message["id"])
        return fired

    def next_run_for(self, row: dict, *, after: datetime | None = None) -> datetime | None:
        return compute_next_run(
            schedule_type=row.get("schedule_type") or "daily",
            time_hhmm=row.get("time_hhmm") or "09:00",
            weekdays=row.get("weekdays") or (),
            interval_minutes=row.get("interval_minutes") or 60,
            timezone_name=row.get("timezone") or DEFAULT_TIMEZONE,
            window_start_hhmm=row.get("window_start_hhmm"),
            window_end_hhmm=row.get("window_end_hhmm"),
            start_date=row.get("start_date"),
            end_date=row.get("end_date"),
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
