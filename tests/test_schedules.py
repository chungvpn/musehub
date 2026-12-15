"""定時討論（scheduled discussions）: time math, CRUD API, the due-trigger.

The timetable is the one place where a bug costs real money — every fire is a
full AI turn — so these tests pin down the parts that are easy to get wrong:

* the next occurrence of every rule shape (daily / weekdays / weekly / interval)
  computed in UTC+8 from a fixed "now";
* at most one run per slot (guarded claim), even when two loops see the row;
* a slot missed while the app was closed is skipped, not replayed;
* the prompt goes through the ordinary ``Hub`` pipeline, so ``@all`` still
  produces two rounds and the replies still land in the room + on the bus.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.attachments import AttachmentStore
from app.config import Settings
from app.db import Database
from app.hub import EventBus, Hub
from app.main import create_app
from app.providers import ProviderRegistry
from app.providers.base import ProviderError
from app.scheduler import (DEFAULT_TIMEZONE, ScheduleError, Scheduler, build_schedule_fields,
                           compute_next_run, describe_schedule, is_expired, normalise_weekdays,
                           slot_is_allowed,
                           parse_hhmm, parse_iso, short_error, to_iso)
from app.security import Security

PASSWORD = "test-pin-1234"
SHANGHAI = timezone(timedelta(hours=8))


def settings_for(tmp_path, **overrides) -> Settings:
    kwargs = dict(
        db_path=str(tmp_path / "hub.db"),
        password=PASSWORD,
        secret="unit-test-secret",
        user_name="使用者",
        muse_reply_timeout=8.0,
        muse_poll_interval=0.2,
        muse_quiet_seconds=0.5,
        api_timeout=8.0,
        history_limit=50,
        max_bot_replies_per_turn=8,
        schedule_tick_seconds=0.05,
        schedule_grace_minutes=15.0,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def at_local(text: str) -> datetime:
    """2026-12-15 09:30 in UTC+8 → aware datetime (Asia/Shanghai is fixed +8)."""
    moment = datetime.fromisoformat(text).replace(tzinfo=SHANGHAI)
    return moment.astimezone(timezone.utc)


def wait_until(predicate, timeout=6.0, interval=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


async def await_until(predicate, timeout=6.0, interval=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


# --------------------------------------------------------------------------- #
# 時間計算
# --------------------------------------------------------------------------- #
def test_daily_picks_today_or_tomorrow():
    # 2026-12-15 is a Tuesday.
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00",
                            after=at_local("2026-12-15 08:00")) == \
        at_local("2026-12-15 09:00")
    # Exactly at the slot means the next one, never the same instant again.
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00",
                            after=at_local("2026-12-15 09:00")) == \
        at_local("2026-12-16 09:00")
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00",
                            after=at_local("2026-12-15 23:30")) == \
        at_local("2026-12-16 09:00")


def test_weekdays_skip_the_weekend():
    friday = "2026-12-18"
    saturday = "2026-12-19"
    next_friday = "2026-12-25"
    assert compute_next_run(schedule_type="weekdays", time_hhmm="09:00",
                            after=at_local(f"{friday} 10:00")) == \
        at_local("2026-12-21 09:00")
    assert compute_next_run(schedule_type="weekdays", time_hhmm="09:00",
                            after=at_local(f"{saturday} 10:00")) == \
        at_local("2026-12-21 09:00")
    assert compute_next_run(schedule_type="weekdays", time_hhmm="09:00",
                            after=at_local(f"{next_friday} 08:00")) == \
        at_local(f"{next_friday} 09:00")


def test_weekly_only_on_the_chosen_days():
    # 2026-12-15 Tuesday; Wed and Fri chosen.
    nxt = compute_next_run(schedule_type="weekly", time_hhmm="07:30", weekdays=[3, 5],
                           after=at_local("2026-12-15 09:00"))
    assert nxt == at_local("2026-12-16 07:30")
    nxt = compute_next_run(schedule_type="weekly", time_hhmm="07:30", weekdays=[3, 5],
                           after=at_local("2026-12-16 08:00"))
    assert nxt == at_local("2026-12-18 07:30")
    # Same weekday, one week later.
    nxt = compute_next_run(schedule_type="weekly", time_hhmm="07:30", weekdays=[2],
                           after=at_local("2026-12-15 08:00"))
    assert nxt == at_local("2026-12-22 07:30")


def test_interval_adds_its_minutes():
    nxt = compute_next_run(schedule_type="interval", interval_minutes=45,
                           after=at_local("2026-12-15 09:00"))
    assert nxt == at_local("2026-12-15 09:45")
    assert parse_iso(to_iso(nxt)) == nxt


def test_timezone_offsets_are_honoured():
    # 09:00 in Tokyo is 00:00 UTC; 09:00 in Shanghai is 01:00 UTC.
    tokyo = compute_next_run(schedule_type="daily", time_hhmm="09:00",
                             timezone_name="Asia/Tokyo", after=at_local("2026-12-15 07:00"))
    shanghai = compute_next_run(schedule_type="daily", time_hhmm="09:00",
                                timezone_name="Asia/Shanghai",
                                after=at_local("2026-12-15 07:00"))
    assert tokyo != shanghai
    assert tokyo == at_local("2026-12-15 08:00")  # 09:00 JST == 08:00 CST
    assert shanghai == at_local("2026-12-15 09:00")


def test_bad_values_are_rejected_with_short_messages():
    with pytest.raises(ValueError):
        parse_hhmm("24:00")
    with pytest.raises(ValueError):
        parse_hhmm("9點")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="weekly", time_hhmm="09:00", weekdays=[])
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="interval", interval_minutes=0)
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="daily", timezone_name="Mars/Olympus")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="hourly")
    with pytest.raises(ValueError):
        normalise_weekdays([0, 1])
    for message in ("不支援的重複方式", "時間格式需為 HH:MM", "請選擇至少一天",
                    "間隔需為 1-1440 分鐘", "不支援的時區"):
        assert len(message) <= 45


def test_hhmm_accepts_a_single_digit_hour():
    assert parse_hhmm("9:05") == (9, 5)
    assert parse_hhmm("09：05") == (9, 5)  # full-width colon from a phone keyboard


def test_weekdays_parse_every_shape_the_api_can_send():
    assert normalise_weekdays([3, 1, 3]) == [1, 3]
    assert normalise_weekdays("1,3,5") == [1, 3, 5]
    assert normalise_weekdays("[1, 3]") == [1, 3]
    assert normalise_weekdays(None) == []
    assert normalise_weekdays([]) == []


def test_summary_lines_read_like_a_person_wrote_them():
    assert describe_schedule({"schedule_type": "daily", "time_hhmm": "09:00"}) == "每天 09:00"
    assert describe_schedule({"schedule_type": "weekdays", "time_hhmm": "09:00"}) == "週一至週五 09:00"
    assert describe_schedule({"schedule_type": "weekly", "time_hhmm": "07:30",
                              "weekdays": [1, 3]}) == "每週一、三 07:30"
    assert describe_schedule({"schedule_type": "weekly", "time_hhmm": "07:30",
                              "weekdays": "[1,2,3,4,5]"}) == "週一至週五 07:30"
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 30}) == "每 30 分鐘"
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 120}) == "每 2 小時"


def test_short_error_stays_within_two_lines():
    assert len(short_error("a" * 200)) <= 40
    assert "\n" not in short_error("第一行\n第二行")


# --------------------------------------------------------------------------- #
# CRUD API
# --------------------------------------------------------------------------- #
def make_bot(client, name="Echo"):
    r = client.post("/api/bots", json={"name": name, "kind": "demo", "emoji": "🐣",
                                       "color": "#3ECF8E"})
    assert r.status_code == 200, r.text
    return r.json()["bot"]


def make_group(client, bots, auto_mode="discuss", name="討論室"):
    r = client.post("/api/rooms", json={"kind": "group", "name": name,
                                        "member_ids": [b["id"] for b in bots],
                                        "auto_mode": auto_mode})
    assert r.status_code == 200, r.text
    return r.json()["room"]


@pytest.fixture()
def room(auth_client):
    bot = make_bot(auth_client)
    return make_group(auth_client, [bot])


def test_create_list_patch_delete(auth_client, room):
    created = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 討論今天重點", "name": "盤前", "schedule_type": "daily",
        "time_hhmm": "09:00",
    })
    assert created.status_code == 200, created.text
    schedule = created.json()["schedule"]
    assert schedule["prompt"] == "@all 討論今天重點"
    assert schedule["name"] == "盤前"
    assert schedule["summary"] == "每天 09:00"
    assert schedule["enabled"] is True
    assert parse_iso(schedule["next_run_at"]) > datetime.now(timezone.utc)
    assert schedule["last_status"] == ""

    listed = auth_client.get(f"/api/rooms/{room['id']}/schedules").json()
    assert [s["id"] for s in listed["schedules"]] == [schedule["id"]]
    assert listed["timezone"] == DEFAULT_TIMEZONE
    assert "interval" in listed["schedule_types"]

    patched = auth_client.patch(f"/api/schedules/{schedule['id']}", json={
        "time_hhmm": "07:30", "schedule_type": "weekdays"})
    assert patched.status_code == 200, patched.text
    row = patched.json()["schedule"]
    assert row["summary"] == "週一至週五 07:30"
    local = parse_iso(row["next_run_at"]).astimezone(SHANGHAI)
    assert (local.hour, local.minute) == (7, 30)
    assert local.isoweekday() <= 5

    # Turning it off clears the next slot; turning it back on schedules a new one.
    off = auth_client.patch(f"/api/schedules/{schedule['id']}", json={"enabled": False})
    assert off.json()["schedule"]["enabled"] is False
    assert off.json()["schedule"]["next_run_at"] is None
    on = auth_client.patch(f"/api/schedules/{schedule['id']}", json={"enabled": True})
    assert on.json()["schedule"]["enabled"] is True
    assert on.json()["schedule"]["next_run_at"]

    assert auth_client.delete(f"/api/schedules/{schedule['id']}").status_code == 200
    assert auth_client.get(f"/api/rooms/{room['id']}/schedules").json()["schedules"] == []
    assert auth_client.patch(f"/api/schedules/{schedule['id']}",
                             json={"name": "x"}).status_code == 404


def test_weekly_schedule_round_trips_its_days(auth_client, room):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 週會", "schedule_type": "weekly", "time_hhmm": "10:00",
        "weekdays": [1, 4]})
    assert r.status_code == 200, r.text
    assert r.json()["schedule"]["weekdays"] == [1, 4]
    assert r.json()["schedule"]["summary"] == "每週一、四 10:00"


def test_interval_schedule_has_no_wall_clock(auth_client, room):
    before = datetime.now(timezone.utc)
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 每半小時看一下", "schedule_type": "interval", "interval_minutes": 30})
    assert r.status_code == 200, r.text
    row = r.json()["schedule"]
    assert row["summary"] == "每 30 分鐘"
    delta = parse_iso(row["next_run_at"]) - before
    assert timedelta(minutes=29) < delta <= timedelta(minutes=31)


@pytest.mark.parametrize("body,detail", [
    ({"prompt": ""}, "請輸入定時內容"),
    ({"prompt": "  "}, "請輸入定時內容"),
    ({"prompt": "hi", "schedule_type": "hourly"}, "不支援的重複方式"),
    ({"prompt": "hi", "time_hhmm": "25:00"}, "時間格式需為 HH:MM"),
    ({"prompt": "hi", "schedule_type": "weekly", "weekdays": []}, "請選擇至少一天"),
    ({"prompt": "hi", "schedule_type": "interval", "interval_minutes": 0}, "間隔需為 1-1440 分鐘"),
    ({"prompt": "hi", "timezone": "Mars/Olympus"}, "不支援的時區"),
    ({"prompt": "hi", "weekdays": [9]}, "星期需為 1-7（週一為 1）"),
])
def test_create_says_what_is_wrong_in_one_short_line(auth_client, room, body, detail):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json=body)
    assert r.status_code == 400
    assert r.json()["detail"] == detail
    assert len(r.json()["detail"]) <= 45


def test_unknown_room_or_schedule_is_404(auth_client):
    assert auth_client.post("/api/rooms/nope/schedules",
                            json={"prompt": "hi"}).status_code == 404
    assert auth_client.get("/api/rooms/nope/schedules").status_code == 404
    assert auth_client.post("/api/schedules/nope/run").status_code == 404
    assert auth_client.delete("/api/schedules/nope").status_code == 404


def test_schedules_need_the_csrf_header(client, auth_client, room):
    bare = TestClient(auth_client.app)
    # A fresh client has no session cookie, so this is 401 — the point is that a
    # logged-in request without X-MuseHub never writes anything.
    auth_client.headers.pop("X-MuseHub", None)
    try:
        r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={"prompt": "hi"})
        assert r.status_code == 403
    finally:
        auth_client.headers.update({"X-MuseHub": "1"})
    assert bare.get(f"/api/rooms/{room['id']}/schedules").status_code == 401


def test_run_now_posts_the_prompt_and_the_bot_answers(auth_client, room):
    created = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@Echo 現在測一次", "schedule_type": "daily", "time_hhmm": "23:59"})
    schedule = created.json()["schedule"]
    next_before = schedule["next_run_at"]

    run = auth_client.post(f"/api/schedules/{schedule['id']}/run")
    assert run.status_code == 200, run.text
    assert run.json()["message"]["text"] == "@Echo 現在測一次"

    def answered():
        msgs = auth_client.get(f"/api/rooms/{room['id']}/messages").json()["messages"]
        return [m for m in msgs if m["sender_type"] == "bot" and m["status"] == "done"]

    assert wait_until(answered, timeout=8.0)
    assert wait_until(lambda: auth_client.get(
        f"/api/rooms/{room['id']}/schedules").json()["schedules"][0]["last_status"] == "ok",
        timeout=5.0)
    after = auth_client.get(f"/api/rooms/{room['id']}/schedules").json()["schedules"][0]
    assert after["next_run_at"] == next_before  # a test run never moves the slot
    assert after["run_count"] == 0


def test_deleting_the_room_deletes_its_schedules(auth_client, room):
    auth_client.post(f"/api/rooms/{room['id']}/schedules", json={"prompt": "hi"})
    assert auth_client.delete(f"/api/rooms/{room['id']}").status_code == 200
    assert auth_client.app.state.db.list_schedules(room_id=room["id"]) == []


# --------------------------------------------------------------------------- #
# 排程器（直接驅動 tick，不動背景迴圈）
# --------------------------------------------------------------------------- #
class FakeProvider:
    def __init__(self, text="這是回覆", error=None, error_kind="provider"):
        self.text = text
        self.error = error
        self.error_kind = error_kind
        self.calls = 0

    async def stream(self, ctx):
        self.calls += 1
        if self.error:
            raise ProviderError(self.error, kind=self.error_kind)
        yield self.text

    async def test(self):
        return {"ok": True, "detail": "ok", "info": {}}

    async def aclose(self):
        return None


@pytest.fixture()
async def harness(tmp_path):
    settings = settings_for(tmp_path)
    db = Database(settings.db_path)
    store = AttachmentStore(str(tmp_path / "uploads"))
    security = Security(settings.password, settings.secret, settings.session_days, store=db)
    bus = EventBus()
    registry = ProviderRegistry(settings)
    hub = Hub(db, settings, registry, bus, security, store=store)
    scheduler = Scheduler(db, hub, bus, settings, tick_seconds=0.05)
    h = SimpleNamespace(settings=settings, db=db, bus=bus, registry=registry, hub=hub,
                        scheduler=scheduler, providers={})

    def provider_for(bot):
        return h.providers[bot["id"]]

    def add_bot(name, provider):
        bot = db.create_bot(name=name, kind="demo", emoji="🤖", color="#6C8CFF",
                            secret_enc="", status="ok")
        h.providers[bot["id"]] = provider
        return bot

    h.add_bot = add_bot
    h.group = lambda bots, auto_mode="none", name="討論室": db.create_room(
        kind="group", name=name, member_ids=[b["id"] for b in bots], auto_mode=auto_mode)
    registry.get = provider_for
    try:
        yield h
    finally:
        await scheduler.aclose()
        await registry.close_all()
        db.close()


def due_schedule(harness, room, *, minutes_ago=1, prompt="@all 討論今天重點", **extra):
    """A schedule whose slot has already passed (so the next tick picks it up)."""
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    payload = dict(schedule_type="daily", time_hhmm="09:00", enabled=True)
    payload.update(extra)
    return harness.db.create_schedule(room_id=room["id"], prompt=prompt,
                                      next_run_at=to_iso(when), **payload)


async def test_tick_sends_the_prompt_and_saves_the_replies(harness):
    a = harness.add_bot("阿明", FakeProvider("我來說 A"))
    b = harness.add_bot("小美", FakeProvider("我來說 B"))
    room = harness.group([a, b])
    schedule = due_schedule(harness, room)

    events = []

    async def pump():
        async for item in harness.bus.subscribe():
            events.append(item)

    watcher = asyncio.create_task(pump())
    await asyncio.sleep(0.05)

    fired = await harness.scheduler.tick()
    assert fired == [schedule["id"]]

    messages = harness.db.list_messages(room["id"])
    assert messages[0]["sender_type"] == "user"
    assert messages[0]["text"] == "@all 討論今天重點"
    # @all is two bounded passes over both members — the ordinary pipeline.
    assert await await_until(lambda: len([m for m in harness.db.list_messages(room["id"])
                                          if m["sender_type"] == "bot"
                                          and m["status"] == "done"]) == 4)

    row = harness.db.get_schedule(schedule["id"])
    assert row["last_status"] == "ok"
    assert row["last_error"] == ""
    assert row["run_count"] == 1
    assert parse_iso(row["next_run_at"]) > datetime.now(timezone.utc)

    await await_until(lambda: any(e["event"] == "message.created"
                                 and e["data"]["message"]["text"] == "@all 討論今天重點"
                                 for e in events), timeout=2.0)
    await await_until(lambda: any(e["event"] == "schedules.changed" for e in events),
                      timeout=2.0)
    assert any(e["event"] == "typing" for e in events)
    watcher.cancel()


async def test_a_slot_never_fires_twice(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, prompt="@all 一次就好")

    assert await harness.scheduler.tick() == [schedule["id"]]
    assert await asyncio.sleep(0.2) is None  # let the turn finish
    assert await harness.scheduler.tick() == []
    assert await harness.scheduler.tick() == []

    user_messages = [m for m in harness.db.list_messages(room["id"])
                     if m["sender_type"] == "user"]
    assert len(user_messages) == 1
    assert harness.db.get_schedule(schedule["id"])["run_count"] == 1


async def test_claim_is_guarded_so_two_loops_cannot_share_a_slot(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot])
    schedule = due_schedule(harness, room)
    stale = schedule["next_run_at"]
    now_text = to_iso(datetime.now(timezone.utc))

    assert harness.db.claim_schedule(schedule["id"], stale, "2030-01-01T00:00:00Z", now_text) is True
    assert harness.db.claim_schedule(schedule["id"], stale, "2030-01-01T00:00:00Z", now_text) is False
    # A disabled schedule cannot be claimed either.
    other = due_schedule(harness, room, enabled=False)
    assert harness.db.claim_schedule(other["id"], other["next_run_at"],
                                     "2030-01-01T00:00:00Z", now_text) is False


async def test_a_missed_slot_is_skipped_not_replayed(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, minutes_ago=180)  # louder than the 15 min grace

    assert await harness.scheduler.tick() == []
    row = harness.db.get_schedule(schedule["id"])
    assert row["last_status"] == "skipped"
    assert row["last_error"] == "錯過排定時間"
    assert row["run_count"] == 1  # the claim still moved the slot forward
    assert parse_iso(row["next_run_at"]) > datetime.now(timezone.utc)
    assert [m for m in harness.db.list_messages(room["id"]) if m["sender_type"] == "user"] == []


async def test_a_late_slot_inside_the_grace_window_still_runs(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, minutes_ago=3, prompt="@all 遲到一點")

    assert await harness.scheduler.tick() == [schedule["id"]]
    assert await await_until(lambda: harness.db.get_schedule(schedule["id"])["last_status"] == "ok")


async def test_disabled_and_future_schedules_are_left_alone(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    due_schedule(harness, room, enabled=False)
    harness.db.create_schedule(room_id=room["id"], prompt="以後再說",
                               next_run_at=to_iso(datetime.now(timezone.utc)
                                                  + timedelta(hours=2)))
    assert await harness.scheduler.tick() == []
    assert [m for m in harness.db.list_messages(room["id"])
            if m["sender_type"] == "user"] == []


async def test_interval_slot_advances_from_now(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, minutes_ago=5, schedule_type="interval",
                            interval_minutes=30, prompt="@all 每半小時")
    before = datetime.now(timezone.utc)
    assert await harness.scheduler.tick() == [schedule["id"]]
    nxt = parse_iso(harness.db.get_schedule(schedule["id"])["next_run_at"])
    # The next slot is 30 minutes from now, not 30 minutes after the missed one
    # (which would sit in the past and fire again on the very next tick).
    assert timedelta(minutes=29) < (nxt - before) <= timedelta(minutes=31)
    assert await harness.scheduler.tick() == []


async def test_a_room_without_members_is_an_error_not_a_crash(harness):
    room = harness.db.create_room(kind="group", name="空群組", member_ids=[])
    schedule = due_schedule(harness, room)
    assert await harness.scheduler.tick() == []
    row = harness.db.get_schedule(schedule["id"])
    assert row["last_status"] == "error"
    assert row["last_error"] == "聊天室沒有成員"


async def test_a_failing_reply_lands_in_last_error(harness):
    bot = harness.add_bot("壞掉", FakeProvider(error="通道錯誤：無法連線", error_kind="auth"))
    room = harness.group([bot])
    schedule = due_schedule(harness, room, prompt="@壞掉 你在嗎")
    assert await harness.scheduler.tick() == [schedule["id"]]
    assert await await_until(
        lambda: harness.db.get_schedule(schedule["id"])["last_status"] == "error")
    row = harness.db.get_schedule(schedule["id"])
    assert "通道錯誤" in row["last_error"]
    assert len(row["last_error"]) <= 45


async def test_a_prompt_nobody_answers_says_so(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="none")  # no @mention → no responder
    schedule = due_schedule(harness, room, prompt="沒有點名")
    assert await harness.scheduler.tick() == [schedule["id"]]
    assert await await_until(
        lambda: harness.db.get_schedule(schedule["id"])["last_status"] == "error")
    assert harness.db.get_schedule(schedule["id"])["last_error"] == "沒有成員回覆（請在內容用 @all）"


async def test_run_now_does_not_move_the_slot(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    nxt = to_iso(datetime.now(timezone.utc) + timedelta(hours=3))
    schedule = harness.db.create_schedule(room_id=room["id"], prompt="@all 先試一次",
                                          next_run_at=nxt)
    message = harness.scheduler.run_now(schedule["id"])
    assert message["text"] == "@all 先試一次"
    row = harness.db.get_schedule(schedule["id"])
    assert row["next_run_at"] == nxt
    assert row["run_count"] == 0
    assert await await_until(lambda: harness.db.get_schedule(schedule["id"])["last_status"] == "ok")
    with pytest.raises(LookupError):
        harness.scheduler.run_now("nope")


async def test_dispatch_refuses_a_broken_schedule(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot])
    with pytest.raises(ScheduleError):
        harness.scheduler.dispatch({"room_id": room["id"], "prompt": "   "})
    with pytest.raises(ScheduleError):
        harness.scheduler.dispatch({"room_id": "gone", "prompt": "hi"})


async def test_a_broken_row_is_switched_off_instead_of_retried_forever(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room)
    harness.db.update_schedule(schedule["id"], time_hhmm="25:99")
    assert await harness.scheduler.tick() == []
    row = harness.db.get_schedule(schedule["id"])
    assert row["enabled"] is False
    assert row["last_status"] == "error"
    assert await harness.scheduler.tick() == []


async def test_the_background_loop_fires_and_stops_cleanly(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, prompt="@all 迴圈測試")
    task = harness.scheduler.start()
    assert task is harness.scheduler.start()  # idempotent
    assert await await_until(
        lambda: [m for m in harness.db.list_messages(room["id"]) if m["sender_type"] == "user"],
        timeout=5.0)
    await harness.scheduler.aclose()
    assert task.cancelled() or task.done()
    assert harness.scheduler._task is None
    assert harness.db.get_schedule(schedule["id"])["run_count"] == 1


# --------------------------------------------------------------------------- #
# 應用程式：lifespan 真的把排程器跑起來
# --------------------------------------------------------------------------- #
def test_the_app_starts_the_scheduler_and_fires_a_due_task(tmp_path):
    settings = settings_for(tmp_path, schedule_tick_seconds=0.1)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
        client.headers.update({"X-MuseHub": "1"})
        assert app.state.scheduler is not None

        bot = make_bot(client)
        room = make_group(client, [bot])
        created = client.post(f"/api/rooms/{room['id']}/schedules", json={
            "prompt": "@Echo 排程上場", "schedule_type": "daily", "time_hhmm": "09:00"})
        schedule = created.json()["schedule"]

        # Move its slot a minute into the past, as if the clock had just come due.
        app.state.db.update_schedule(
            schedule["id"],
            next_run_at=to_iso(datetime.now(timezone.utc) - timedelta(minutes=1)))

        def fired():
            msgs = client.get(f"/api/rooms/{room['id']}/messages").json()["messages"]
            return any(m["sender_type"] == "user" and m["text"] == "@Echo 排程上場"
                       for m in msgs)

        assert wait_until(fired, timeout=8.0)
        assert wait_until(lambda: any(
            m["sender_type"] == "bot" and m["status"] == "done"
            for m in client.get(f"/api/rooms/{room['id']}/messages").json()["messages"]),
            timeout=8.0)
        assert wait_until(lambda: client.get(
            f"/api/rooms/{room['id']}/schedules").json()["schedules"][0]["last_status"] == "ok",
            timeout=5.0)
        row = client.get(f"/api/rooms/{room['id']}/schedules").json()["schedules"][0]
        assert row["run_count"] == 1
        assert parse_iso(row["next_run_at"]) > datetime.now(timezone.utc)
    # Leaving the context closed the lifespan; the loop task must be gone.
    assert app.state.scheduler._task is None


# --------------------------------------------------------------------------- #
# v1.4.5：有效區間（每日時段／日期區間）
# --------------------------------------------------------------------------- #
def test_a_same_day_window_wakes_up_at_its_opening():
    # 每隔 60 分鐘，但只在 09:00–13:30 之間（例：盤中）。
    window = dict(window_start_hhmm="09:00", window_end_hhmm="13:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 08:00"),
                            **window) == at_local("2026-12-15 09:00")
    # 已經在時段裡：從時段開放的那個格點往下走，不會從現在多加一小時。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 09:40"),
                            **window) == at_local("2026-12-15 10:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 10:00"),
                            **window) == at_local("2026-12-15 11:00")


def test_a_window_that_cannot_hold_another_step_moves_to_tomorrow():
    window = dict(window_start_hhmm="09:00", window_end_hhmm="13:30")
    # 13:10 + 60 分鐘會落在 14:10（時段外）→ 明天早上 09:00。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 13:10"),
                            **window) == at_local("2026-12-16 09:00")
    # 時段已經結束也一樣。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 14:00"),
                            **window) == at_local("2026-12-16 09:00")
    # 間隔比時段還長：一天只跑第一格。
    midday = compute_next_run(schedule_type="interval", interval_minutes=600, after=at_local("2026-12-15 09:30"),
                              **window)
    assert midday == at_local("2026-12-16 09:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=600, after=at_local("2026-12-15 08:00"),
                            **window) == at_local("2026-12-15 09:00")


def test_an_overnight_window_spans_midnight():
    # 21:30–04:00：深夜與凌晨都算在內。
    window = dict(window_start_hhmm="21:30", window_end_hhmm="04:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 20:00"),
                            **window) == at_local("2026-12-15 21:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 23:10"),
                            **window) == at_local("2026-12-15 23:30")
    # 02:00 屬於「昨晚 21:30 開始的那一段」，下一格是 02:30，不是今晚。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-16 02:00"),
                            **window) == at_local("2026-12-16 02:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-16 03:40"),
                            **window) == at_local("2026-12-16 21:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-16 04:30"),
                            **window) == at_local("2026-12-16 21:30")


def test_one_sided_windows_open_up_to_midnight():
    only_start = dict(window_start_hhmm="09:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 07:00"),
                            **only_start) == at_local("2026-12-15 09:00")
    # 格點從時段開始算（09:00 + N×60 分鐘），所以 22:30 的下一格是 23:00。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 22:30"),
                            **only_start) == at_local("2026-12-15 23:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 23:10"),
                            **only_start) == at_local("2026-12-16 09:00")
    only_end = dict(window_end_hhmm="10:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 09:30"),
                            **only_end) == at_local("2026-12-15 10:00")
    # 10:00 之後就沒有了，等明天。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, after=at_local("2026-12-15 10:05"),
                            **only_end) == at_local("2026-12-16 00:00")


def test_window_is_respected_by_the_wall_clock_modes_too():
    # 每天 09:00，但時段是 08:00–10:00：照樣 09:00。
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", window_start_hhmm="08:00",
                            window_end_hhmm="10:00", after=at_local("2026-12-15 07:00")) == \
        at_local("2026-12-15 09:00")
    # 每天 02:00 ＋ 跨夜時段 21:30–04:00：凌晨兩點那一次是合法的。
    assert compute_next_run(schedule_type="daily", time_hhmm="02:00", window_start_hhmm="21:30",
                            window_end_hhmm="04:00", after=at_local("2026-12-16 01:00")) == \
        at_local("2026-12-16 02:00")
    # 時間落在時段外（手改資料庫才可能）：改在當天時段開始時跑，不會永遠不算。
    outside = compute_next_run(schedule_type="daily", time_hhmm="23:00", window_start_hhmm="09:00",
                               window_end_hhmm="13:30", after=at_local("2026-12-15 08:00"))
    assert outside is not None and outside > at_local("2026-12-15 08:00")


def test_a_future_start_date_is_never_skipped():
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", start_date="2027-01-05",
                            after=at_local("2026-12-15 08:00")) == at_local("2027-01-05 09:00")
    assert compute_next_run(schedule_type="weekdays", time_hhmm="09:00", start_date="2026-12-19",
                            after=at_local("2026-12-15 08:00")) == at_local("2026-12-21 09:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60, start_date="2027-01-05",
                            after=at_local("2026-12-15 08:00")) == at_local("2027-01-05 00:00")


def test_the_end_date_is_the_last_day():
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", end_date="2026-12-15",
                            after=at_local("2026-12-15 08:00")) == at_local("2026-12-15 09:00")
    # 最後一天的時段用完了 → 沒有下一次。
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", end_date="2026-12-15",
                            after=at_local("2026-12-15 09:00")) is None
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", end_date="2026-12-14",
                            after=at_local("2026-12-15 08:00")) is None
    # interval 也不能跨過 end_date。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, end_date="2026-12-15",
                            after=at_local("2026-12-15 23:30")) is None
    assert compute_next_run(schedule_type="interval", interval_minutes=60, end_date="2026-12-15",
                            after=at_local("2026-12-14 23:30")) == at_local("2026-12-15 00:30")


def test_dates_and_window_together():
    # 12/15–12/20 之間、每天 09:00–13:30、每 60 分鐘。
    combo = dict(schedule_type="interval", interval_minutes=60, window_start_hhmm="09:00",
                 window_end_hhmm="13:30", start_date="2026-12-15", end_date="2026-12-20")
    assert compute_next_run(after=at_local("2026-12-20 13:10"), **combo) is None
    assert compute_next_run(after=at_local("2026-12-19 13:10"), **combo) == at_local("2026-12-20 09:00")
    assert compute_next_run(after=at_local("2026-12-21 08:00"), **combo) is None


def test_window_and_date_values_are_validated_shortly():
    assert len("日期格式需為 YYYY-MM-DD") <= 45
    assert len("結束日期不可早於開始日期") <= 45
    assert len("開始與結束時間不可相同") <= 45
    assert len("時間需在有效時段內") <= 45
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="daily", start_date="2026/12/15")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="daily", end_date="2026-02-30")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="daily", start_date="2026-12-20", end_date="2026-12-15")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="interval", window_start_hhmm="25:00")
    with pytest.raises(ValueError):
        compute_next_run(schedule_type="interval", window_start_hhmm="09:00", window_end_hhmm="09:00")


def test_describe_schedule_shows_the_window_and_the_dates():
    base = {"schedule_type": "interval", "interval_minutes": 60,
            "window_start_hhmm": "09:00", "window_end_hhmm": "13:30",
            "start_date": "2026-12-15", "end_date": "2026-12-20"}
    assert describe_schedule(base) == "每 1 小時（09:00–13:30・12/15–12/20）"
    assert describe_schedule({**base, "start_date": None, "end_date": None}) == "每 1 小時（09:00–13:30）"
    assert describe_schedule({**base, "window_end_hhmm": None, "end_date": None,
                              "start_date": None}) == "每 1 小時（09:00 後）"
    assert describe_schedule({**base, "window_start_hhmm": None, "start_date": None,
                              "end_date": None}) == "每 1 小時（13:30 前）"
    assert describe_schedule({"schedule_type": "daily", "time_hhmm": "09:00",
                              "window_start_hhmm": "08:00", "window_end_hhmm": "10:00"}) == \
        "每天 09:00（08:00–10:00）"
    assert describe_schedule({"schedule_type": "daily", "time_hhmm": "09:00",
                              "end_date": "2026-12-20"}) == "每天 09:00（至 12/20）"
    assert describe_schedule({"schedule_type": "daily", "time_hhmm": "09:00"}) == "每天 09:00"


def test_is_expired_only_looks_at_the_end_date():
    today = datetime.now(SHANGHAI).date()
    assert is_expired({"end_date": None}) is False
    assert is_expired({"end_date": today.isoformat()}) is False
    assert is_expired({"end_date": (today - timedelta(days=1)).isoformat()}) is True
    assert is_expired({"end_date": "亂寫"}) is False  # 壞資料不該讓整份清單爆掉


def test_build_schedule_fields_normalises_the_window():
    fields = build_schedule_fields({
        "prompt": "hi", "schedule_type": "interval", "interval_minutes": 30,
        "window_start_hhmm": "9:05", "window_end_hhmm": "13:30",
        "start_date": "2026-12-15", "end_date": ""})
    assert fields["window_start_hhmm"] == "09:05"
    assert fields["window_end_hhmm"] == "13:30"
    assert fields["start_date"] == "2026-12-15"
    assert fields["end_date"] is None
    # 舊的呼叫端（不帶新欄位）仍然是「不限」。
    legacy = build_schedule_fields({"prompt": "hi"})
    assert legacy["window_start_hhmm"] is None and legacy["end_date"] is None


def test_a_wall_clock_time_outside_the_window_is_refused():
    with pytest.raises(ValueError) as exc:
        build_schedule_fields({"prompt": "hi", "schedule_type": "daily", "time_hhmm": "23:00",
                               "window_start_hhmm": "09:00", "window_end_hhmm": "13:30"})
    assert str(exc.value) == "時間需在有效時段內"
    # interval 不看固定時間，所以不檢查。
    build_schedule_fields({"prompt": "hi", "schedule_type": "interval",
                           "window_start_hhmm": "09:00", "window_end_hhmm": "13:30"})


# --------------------------------------------------------------------------- #
# v1.4.5：API 與 UI 接線
# --------------------------------------------------------------------------- #
def test_create_with_a_window_round_trips(auth_client, room):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 盤中看一下", "schedule_type": "interval", "interval_minutes": 60,
        "window_start_hhmm": "09:00", "window_end_hhmm": "13:30",
        "start_date": "2026-12-15", "end_date": "2026-12-20"})
    assert r.status_code == 200, r.text
    row = r.json()["schedule"]
    assert row["window_start_hhmm"] == "09:00"
    assert row["window_end_hhmm"] == "13:30"
    assert row["start_date"] == "2026-12-15"
    assert row["end_date"] == "2026-12-20"
    assert row["expired"] is False
    assert row["summary"].startswith("每 1 小時（09:00–13:30・12/15–12/20）")

    patched = auth_client.patch(f"/api/schedules/{row['id']}", json={
        "window_start_hhmm": "", "window_end_hhmm": "", "start_date": "", "end_date": ""})
    assert patched.status_code == 200, patched.text
    cleared = patched.json()["schedule"]
    assert cleared["window_start_hhmm"] is None and cleared["end_date"] is None
    assert cleared["summary"] == "每 1 小時"


@pytest.mark.parametrize("body,detail", [
    ({"prompt": "hi", "start_date": "2026/12/15"}, "日期格式需為 YYYY-MM-DD"),
    ({"prompt": "hi", "end_date": "12-20"}, "日期格式需為 YYYY-MM-DD"),
    ({"prompt": "hi", "start_date": "2026-12-20", "end_date": "2026-12-15"}, "結束日期不可早於開始日期"),
    ({"prompt": "hi", "schedule_type": "interval", "window_start_hhmm": "09:00",
      "window_end_hhmm": "09:00"}, "開始與結束時間不可相同"),
    ({"prompt": "hi", "schedule_type": "daily", "time_hhmm": "23:00",
      "window_start_hhmm": "09:00", "window_end_hhmm": "13:30"}, "時間需在有效時段內"),
])
def test_bad_windows_are_one_short_400(auth_client, room, body, detail):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json=body)
    assert r.status_code == 400
    assert r.json()["detail"] == detail
    assert len(r.json()["detail"]) <= 45


def test_a_schedule_created_after_its_window_is_already_finished(auth_client, room):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 早就過了", "end_date": "2020-01-01"})
    assert r.status_code == 200, r.text
    row = r.json()["schedule"]
    assert row["expired"] is True
    assert row["enabled"] is False
    assert row["next_run_at"] is None
    assert row["last_status"] == "expired"


def test_an_old_database_gains_the_window_columns(tmp_path):
    """v1.4.4 的資料庫直接升級：欄位補上、舊排程照原樣跑。"""
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE scheduled_tasks (
            id TEXT PRIMARY KEY, room_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
            prompt TEXT NOT NULL DEFAULT '', schedule_type TEXT NOT NULL DEFAULT 'daily',
            time_hhmm TEXT NOT NULL DEFAULT '09:00', weekdays TEXT NOT NULL DEFAULT '[]',
            interval_minutes INTEGER NOT NULL DEFAULT 60,
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            enabled INTEGER NOT NULL DEFAULT 1, last_run_at TEXT, next_run_at TEXT,
            last_status TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
            run_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    conn.execute("INSERT INTO scheduled_tasks (id, room_id, prompt, schedule_type, time_hhmm,"
                 " next_run_at, created_at, updated_at) VALUES"
                 " ('s1','r1','@all 舊排程','daily','09:00','2030-01-01T01:00:00Z','x','x')")
    conn.commit()
    conn.close()

    db = Database(str(path))
    try:
        row = db.get_schedule("s1")
        assert row["summary"] == "每天 09:00"
        assert row["window_start_hhmm"] is None and row["window_end_hhmm"] is None
        assert row["start_date"] is None and row["end_date"] is None
        assert row["expired"] is False
        assert row["prompt"] == "@all 舊排程"
        # 舊排程的時間計算跟 1.4.4 一樣。
        assert compute_next_run(schedule_type="daily", time_hhmm="09:00",
                                after=at_local("2026-12-15 08:00")) == at_local("2026-12-15 09:00")
        # 新欄位可以寫進去。
        updated = db.update_schedule("s1", window_start_hhmm="09:00", window_end_hhmm="13:30")
        assert updated["summary"] == "每天 09:00（09:00–13:30）"
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# v1.4.5：排程器遇到時段與截止日期
# --------------------------------------------------------------------------- #
async def test_an_interval_inside_a_window_only_fires_inside_it(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    now_local = datetime.now(SHANGHAI)
    # 一個「現在就在時段裡」的視窗：從現在這一分鐘到 +1 小時。
    start = (now_local - timedelta(minutes=1)).strftime("%H:%M")
    end = (now_local + timedelta(hours=1)).strftime("%H:%M")
    if start >= end:  # 跨夜的那一分鐘，跳過這條（另一條測試顧到了）
        pytest.skip("現在正好在跨夜邊界")
    schedule = due_schedule(harness, room, minutes_ago=1, schedule_type="interval",
                            interval_minutes=30, window_start_hhmm=start,
                            window_end_hhmm=end, prompt="@all 時段內")
    assert await harness.scheduler.tick() == [schedule["id"]]
    nxt = parse_iso(harness.db.get_schedule(schedule["id"])["next_run_at"])
    assert nxt > datetime.now(timezone.utc)
    local = nxt.astimezone(SHANGHAI)
    assert start <= local.strftime("%H:%M") <= end


async def test_the_last_slot_fires_and_then_the_row_rests(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    today = datetime.now(SHANGHAI).date().isoformat()
    schedule = due_schedule(harness, room, minutes_ago=1, end_date=today, prompt="@all 最後一次")
    assert await harness.scheduler.tick() == [schedule["id"]]

    row = harness.db.get_schedule(schedule["id"])
    assert row["next_run_at"] is None
    assert row["enabled"] is False  # 不會再跑，但那一列還看得到
    assert await await_until(lambda: harness.db.get_schedule(schedule["id"])["last_status"] == "ok")
    assert [m for m in harness.db.list_messages(room["id"]) if m["sender_type"] == "user"]


async def test_a_schedule_past_its_end_date_is_put_to_rest(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    schedule = due_schedule(harness, room, minutes_ago=1, end_date="2020-01-01")
    assert await harness.scheduler.tick() == []
    row = harness.db.get_schedule(schedule["id"])
    assert row["enabled"] is False
    assert row["next_run_at"] is None
    assert row["last_status"] == "expired"
    assert [m for m in harness.db.list_messages(room["id"]) if m["sender_type"] == "user"] == []


async def test_a_future_start_date_is_not_pulled_forward(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    future = (datetime.now(SHANGHAI).date() + timedelta(days=5)).isoformat()
    schedule = due_schedule(harness, room, minutes_ago=1, start_date=future)
    assert await harness.scheduler.tick() == [schedule["id"]]
    row = harness.db.get_schedule(schedule["id"])
    assert parse_iso(row["next_run_at"]).astimezone(SHANGHAI).date().isoformat() >= future


# --------------------------------------------------------------------------- #
# v1.4.6：間隔模式的執行日（每天／上班日／自選星期）
# --------------------------------------------------------------------------- #
WORKDAYS = [1, 2, 3, 4, 5]
MARKET = dict(window_start_hhmm="09:00", window_end_hhmm="13:30")


def test_an_interval_on_workdays_jumps_over_the_weekend():
    # 2026-12-18 是週五；09:00–13:30 每 60 分鐘，13:10 的下一步放不下 → 週一 09:00。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-18 13:10"),
                            **MARKET) == at_local("2026-12-21 09:00")
    # 時段內照間隔走，週五不會提前收工。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-18 09:40"),
                            **MARKET) == at_local("2026-12-18 10:00")
    # 週末兩天整個不算：週六／週日醒來，下一次都是週一 09:00。
    for day in ("2026-12-19", "2026-12-20"):
        for hhmm in ("08:00", "10:00", "13:20", "23:00"):
            assert compute_next_run(schedule_type="interval", interval_minutes=60,
                                    weekdays=WORKDAYS, after=at_local(f"{day} {hhmm}"),
                                    **MARKET) == at_local("2026-12-21 09:00")
    # 每天早上第一個仍然是 09:00（週一到週五都一樣）。
    for day in ("2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"):
        assert compute_next_run(schedule_type="interval", interval_minutes=60,
                                weekdays=WORKDAYS, after=at_local(f"{day} 07:30"),
                                **MARKET) == at_local(f"{day} 09:00")


def test_an_interval_on_custom_days_only_uses_those_days():
    # 2026-12-15 週二；只選一、三、五 → 週三 09:30。
    assert compute_next_run(schedule_type="interval", interval_minutes=30,
                            weekdays=[1, 3, 5], after=at_local("2026-12-15 09:00")) == \
        at_local("2026-12-16 09:30")
    # 週五深夜跨過午夜 → 跳過週六日，下週一 00:15。
    assert compute_next_run(schedule_type="interval", interval_minutes=30,
                            weekdays=[1, 3, 5], after=at_local("2026-12-18 23:45")) == \
        at_local("2026-12-21 00:15")
    # 只選週末：週五 → 週六。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=[6, 7], after=at_local("2026-12-18 22:00")) == \
        at_local("2026-12-19 23:00")


def test_an_interval_without_a_window_keeps_its_clock_on_execution_days():
    # 沒有時段時「每隔 N 分鐘」從現在起算；週六 10:00 + 60 分鐘落在週六 → 推到週一 11:00。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-19 10:00")) == \
        at_local("2026-12-21 11:00")
    # 週五 23:30 + 60 = 週六 00:30 → 週一 00:30。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-18 23:30")) == \
        at_local("2026-12-21 00:30")


def test_an_overnight_interval_belongs_to_the_day_it_opened():
    night = dict(window_start_hhmm="21:30", window_end_hhmm="04:00")
    # 週五晚上開的場次跑到週六凌晨。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-18 21:00"),
                            **night) == at_local("2026-12-18 21:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-18 23:10"),
                            **night) == at_local("2026-12-18 23:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-19 02:00"),
                            **night) == at_local("2026-12-19 02:30")
    # 週六凌晨的場次結束後，下一次是週一 21:30；週六、週日晚上不開場。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-19 03:40"),
                            **night) == at_local("2026-12-21 21:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-19 21:00"),
                            **night) == at_local("2026-12-21 21:30")
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=WORKDAYS, after=at_local("2026-12-20 22:00"),
                            **night) == at_local("2026-12-21 21:30")


def test_an_interval_without_weekdays_is_still_every_day():
    # 1.4.5 的資料（weekdays 空）行為完全不變：週五收工接週六。
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            after=at_local("2026-12-18 13:10"), **MARKET) == \
        at_local("2026-12-19 09:00")
    assert compute_next_run(schedule_type="interval", interval_minutes=60,
                            weekdays=[], after=at_local("2026-12-18 13:10"), **MARKET) == \
        at_local("2026-12-19 09:00")
    # 每天＋時段、沒有執行日限制時，「執行日」不會被舊資料誤套。
    assert compute_next_run(schedule_type="daily", time_hhmm="09:00", weekdays=WORKDAYS,
                            after=at_local("2026-12-19 10:00")) == at_local("2026-12-20 09:00")


def test_slot_is_allowed_cares_about_the_execution_day():
    workdays = {"schedule_type": "interval", "weekdays": WORKDAYS,
                "window_start_hhmm": "09:00", "window_end_hhmm": "13:30",
                "timezone": "Asia/Shanghai"}
    assert slot_is_allowed(workdays, at_local("2026-12-18 10:00")) is True   # 週五
    assert slot_is_allowed(workdays, at_local("2026-12-19 10:00")) is False  # 週六
    assert slot_is_allowed(workdays, at_local("2026-12-20 10:00")) is False  # 週日
    # 跨夜：凌晨那一段看前一天開場的星期。
    night = {"schedule_type": "interval", "weekdays": WORKDAYS,
             "window_start_hhmm": "21:30", "window_end_hhmm": "04:00",
             "timezone": "Asia/Shanghai"}
    assert slot_is_allowed(night, at_local("2026-12-19 02:00")) is True      # 週五的場次
    assert slot_is_allowed(night, at_local("2026-12-19 22:00")) is False     # 週六不開場
    weekend = {**night, "weekdays": [6]}
    assert slot_is_allowed(weekend, at_local("2026-12-19 02:00")) is False   # 週五的場次
    assert slot_is_allowed(weekend, at_local("2026-12-20 02:00")) is True    # 週六的場次
    # 每天（weekdays 空）與 wall-clock 模式不受影響。
    assert slot_is_allowed({"schedule_type": "interval", "weekdays": [],
                            "window_start_hhmm": "09:00", "window_end_hhmm": "13:30",
                            "timezone": "Asia/Shanghai"},
                           at_local("2026-12-19 10:00")) is True
    assert slot_is_allowed({"schedule_type": "daily", "weekdays": WORKDAYS,
                            "timezone": "Asia/Shanghai"},
                           at_local("2026-12-19 10:00")) is True
    assert slot_is_allowed(workdays, None) is False


def test_the_summary_says_which_days_an_interval_runs():
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 60,
                              "weekdays": [1, 2, 3, 4, 5], **MARKET}) == \
        "週一到週五 每 1 小時（09:00–13:30）"
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 30,
                              "weekdays": [1, 3, 5]}) == "每週一、三、五 每 30 分鐘"
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 60,
                              "weekdays": [], **MARKET}) == "每 1 小時（09:00–13:30）"
    assert describe_schedule({"schedule_type": "interval", "interval_minutes": 60,
                              "weekdays": [6, 7]}) == "每週六、日 每 1 小時"


def test_interval_weekdays_are_validated_with_a_short_message():
    assert normalise_weekdays([1, 2, 3, 4, 5]) == WORKDAYS
    assert len("星期需為 1-7（週一為 1）") <= 45
    for bad in ([0], [8], ["一"], [-1]):
        with pytest.raises(ValueError) as exc:
            compute_next_run(schedule_type="interval", interval_minutes=60, weekdays=bad,
                             after=at_local("2026-12-15 09:00"))
        assert str(exc.value) == "星期需為 1-7（週一為 1）"
    # 空白＝每天，不算錯誤。
    assert compute_next_run(schedule_type="interval", interval_minutes=60, weekdays=None,
                            after=at_local("2026-12-15 09:00")) == at_local("2026-12-15 10:00")


def test_create_an_interval_with_execution_days_round_trips(auth_client, room):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "@all 盤中看一下", "name": "盤中", "schedule_type": "interval",
        "interval_minutes": 60, "weekdays": [1, 2, 3, 4, 5],
        "window_start_hhmm": "09:00", "window_end_hhmm": "13:30"})
    assert r.status_code == 200, r.text
    row = r.json()["schedule"]
    assert row["weekdays"] == WORKDAYS
    assert row["summary"] == "週一到週五 每 1 小時（09:00–13:30）"
    # 下一次一定落在週一到週五，而且時段內。
    local = parse_iso(row["next_run_at"]).astimezone(SHANGHAI)
    assert local.isoweekday() <= 5
    assert (local.hour, local.minute) <= (13, 30)

    # 改成自選星期（二、四）。
    patched = auth_client.patch(f"/api/schedules/{row['id']}", json={"weekdays": [2, 4]})
    assert patched.status_code == 200, patched.text
    changed = patched.json()["schedule"]
    assert changed["weekdays"] == [2, 4]
    assert changed["summary"] == "每週二、四 每 1 小時（09:00–13:30）"
    assert parse_iso(changed["next_run_at"]).astimezone(SHANGHAI).isoweekday() in (2, 4)

    # 清空＝每天，摘要回到沒有執行日。
    cleared = auth_client.patch(f"/api/schedules/{row['id']}", json={"weekdays": []})
    assert cleared.json()["schedule"]["weekdays"] == []
    assert cleared.json()["schedule"]["summary"] == "每 1 小時（09:00–13:30）"


@pytest.mark.parametrize("weekdays", [[0], [8], [1, 9], [-1]])
def test_an_interval_with_a_bad_execution_day_is_one_short_400(auth_client, room, weekdays):
    r = auth_client.post(f"/api/rooms/{room['id']}/schedules", json={
        "prompt": "hi", "schedule_type": "interval", "interval_minutes": 30,
        "weekdays": weekdays})
    assert r.status_code == 400
    assert r.json()["detail"] == "星期需為 1-7（週一為 1）"
    assert len(r.json()["detail"]) <= 45


def test_build_schedule_fields_keeps_interval_weekdays():
    fields = build_schedule_fields({"prompt": "hi", "schedule_type": "interval",
                                    "interval_minutes": 30, "weekdays": [5, 1, 5]})
    assert fields["weekdays"] == [1, 5]
    # 不帶 weekdays 的舊呼叫端仍然是每天。
    assert build_schedule_fields({"prompt": "hi", "schedule_type": "interval"})["weekdays"] == []


async def test_an_interval_scheduler_run_lands_on_an_execution_day(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    now_local = datetime.now(SHANGHAI)
    start = (now_local - timedelta(minutes=1)).strftime("%H:%M")
    end = (now_local + timedelta(hours=1)).strftime("%H:%M")
    if start >= end:
        pytest.skip("現在正好在跨夜邊界")
    schedule = due_schedule(harness, room, minutes_ago=1, schedule_type="interval",
                            interval_minutes=30, weekdays=[now_local.isoweekday()],
                            window_start_hhmm=start, window_end_hhmm=end,
                            prompt="@all 上班日盤中")
    assert await harness.scheduler.tick() == [schedule["id"]]
    nxt = parse_iso(harness.db.get_schedule(schedule["id"])["next_run_at"])
    assert nxt > datetime.now(timezone.utc)
    assert nxt.astimezone(SHANGHAI).isoweekday() == now_local.isoweekday()


async def test_a_last_slot_on_a_day_that_is_not_an_execution_day_does_not_fire(harness):
    bot = harness.add_bot("阿明", FakeProvider())
    room = harness.group([bot], auto_mode="discuss")
    today = datetime.now(SHANGHAI).date()
    other_days = [d for d in range(1, 8) if d != today.isoweekday()][:2]
    schedule = due_schedule(harness, room, minutes_ago=1, schedule_type="interval",
                            interval_minutes=30, weekdays=other_days,
                            end_date=today.isoformat(), prompt="@all 不該在今天跑")
    assert await harness.scheduler.tick() == []
    row = harness.db.get_schedule(schedule["id"])
    assert row["enabled"] is False
    assert row["next_run_at"] is None
    assert row["last_status"] == "expired"
    assert [m for m in harness.db.list_messages(room["id"]) if m["sender_type"] == "user"] == []
