"""API + orchestration tests against the real FastAPI app and SQLite store."""

import asyncio
import time

import pytest

from app.hub import EventBus
from app.providers.base import ProviderError


# -- helpers ---------------------------------------------------------------
def wait_for(predicate, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class FakeProvider:
    def __init__(self, text="這是回覆", error=None, error_kind="provider",
                 delay=0.0, chunks=1):
        self.text = text
        self.error = error
        self.error_kind = error_kind
        self.delay = delay
        self.chunks = chunks
        self.contexts = []

    async def stream(self, ctx):
        self.contexts.append(ctx)
        if self.error:
            raise ProviderError(self.error, kind=self.error_kind)
        size = max(1, len(self.text) // self.chunks)
        for i in range(0, len(self.text), size):
            if ctx.cancelled():
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            yield self.text[i:i + size]

    async def test(self):
        return {"ok": True, "detail": "ok", "info": {"vm_id": "vm-1"}}

    async def aclose(self):
        return None


class SequencedProvider(FakeProvider):
    """Different replies per call, so round 1 and round 2 can differ."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies

    async def stream(self, ctx):
        self.contexts.append(ctx)
        spec = self.replies[min(len(self.contexts) - 1, len(self.replies) - 1)]
        text = spec.get("text", "回覆")
        delay = spec.get("delay", 0.0)
        chunks = spec.get("chunks", 1)
        size = max(1, len(text) // chunks)
        for i in range(0, len(text), size):
            if ctx.cancelled():
                return
            if delay:
                await asyncio.sleep(delay)
            yield text[i:i + size]


def install(app, mapping):
    """Route every bot id in ``mapping`` to a FakeProvider."""
    app.state.registry.get = lambda bot: mapping[bot["id"]]


def make_bot(client, name="Echo", kind="demo", **extra):
    body = {"name": name, "kind": kind, "emoji": "🐣", "color": "#3ECF8E"}
    body.update(extra)
    r = client.post("/api/bots", json=body)
    assert r.status_code == 200, r.text
    return r.json()["bot"]


def make_room(client, **body):
    r = client.post("/api/rooms", json=body)
    assert r.status_code == 200, r.text
    return r.json()["room"]


def send(client, room_id, text):
    r = client.post(f"/api/rooms/{room_id}/messages", json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()["message"]


def messages(client, room_id):
    return client.get(f"/api/rooms/{room_id}/messages?limit=100").json()["messages"]


# -- auth ------------------------------------------------------------------
def test_api_requires_login(client):
    assert client.get("/api/bots").status_code == 401
    assert client.get("/api/rooms").status_code == 401
    assert client.post("/api/rooms", json={"kind": "group"}).status_code == 401
    # The shell and PWA files stay public so the login screen can load.
    assert client.get("/").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200


def test_login_rejects_wrong_password(client):
    r = client.post("/api/login", json={"password": "nope"})
    assert r.status_code == 401
    assert "密碼" in r.json()["detail"]


def test_csrf_header_required(auth_client):
    r = auth_client.post("/api/bots", json={"name": "X", "kind": "demo"},
                         headers={"X-MuseHub": ""})
    assert r.status_code == 403


def test_logout_clears_session(auth_client):
    assert auth_client.post("/api/logout").status_code == 200
    auth_client.cookies.clear()
    assert auth_client.get("/api/bots").status_code == 401


def test_login_rate_limit(tmp_path):
    from app.main import create_app
    from tests.conftest import make_settings
    from fastapi.testclient import TestClient

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as c:
        for _ in range(8):
            assert c.post("/api/login", json={"password": "bad"}).status_code == 401
        assert c.post("/api/login", json={"password": "bad"}).status_code == 429


# -- bots ------------------------------------------------------------------
def test_ten_muse_slots_seeded(auth_client):
    bots = auth_client.get("/api/bots").json()["bots"]
    assert len(bots) == 10
    assert all(b["kind"] == "muse" and not b["has_secret"] for b in bots)
    assert [b["name"] for b in bots][0] == "Muse 01"
    assert len({b["emoji"] for b in bots}) == 10


def test_bot_crud_never_leaks_secret(auth_client):
    bot = make_bot(auth_client, "GPT", kind="openai", model="gpt-4o-mini",
                   base_url="https://api.openai.com/v1", secret="sk-super-secret")
    assert bot["has_secret"] is True
    assert "secret" not in bot and "secret_enc" not in bot
    raw = auth_client.get("/api/bots").text
    assert "sk-super-secret" not in raw

    r = auth_client.patch(f"/api/bots/{bot['id']}", json={"name": "GPT 2"})
    assert r.json()["bot"]["name"] == "GPT 2"

    assert auth_client.delete(f"/api/bots/{bot['id']}").status_code == 200
    assert all(b["id"] != bot["id"] for b in auth_client.get("/api/bots").json()["bots"])


def test_muse_cookie_is_validated_and_normalised(auth_client):
    bad = auth_client.post("/api/bots", json={"name": "M", "kind": "muse", "secret": "foo=bar"})
    assert bad.status_code == 400
    assert "hatch_sess" in bad.json()["detail"]

    ok = auth_client.post("/api/bots", json={
        "name": "M", "kind": "muse",
        "secret": "hatch_sess=abc; hatch_gw=g"})
    assert ok.status_code == 200
    assert ok.json()["bot"]["has_secret"] is True


def test_bot_test_endpoint(auth_client):
    bot = make_bot(auth_client, "Echo")
    fake = FakeProvider()
    install(auth_client.app, {bot["id"]: fake})
    r = auth_client.post(f"/api/bots/{bot['id']}/test")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["ok"] is True
    assert r.json()["bot"]["status"] == "ok"
    assert r.json()["bot"]["vm_id"] == "vm-1"


def test_bot_test_failure_is_clear(auth_client):
    bot = make_bot(auth_client, "Echo")

    class FailingTest(FakeProvider):
        async def test(self):
            raise ProviderError("Cookie 已失效", kind="auth")

    install(auth_client.app, {bot["id"]: FailingTest()})
    r = auth_client.post(f"/api/bots/{bot['id']}/test")
    assert r.status_code == 400
    assert auth_client.get("/api/bots").json()["bots"][-1]["status"] == "auth"


# -- rooms -----------------------------------------------------------------
def test_direct_room_is_unique_per_bot(auth_client):
    bot = make_bot(auth_client, "Solo")
    first = make_room(auth_client, kind="direct", bot_id=bot["id"])
    again = auth_client.post("/api/rooms", json={"kind": "direct", "bot_id": bot["id"]}).json()
    assert again["existing"] is True
    assert again["room"]["id"] == first["id"]
    assert len(auth_client.get("/api/rooms").json()["rooms"]) == 1


def test_group_validation(auth_client):
    assert auth_client.post("/api/rooms", json={"kind": "group", "member_ids": []}).status_code == 400
    assert auth_client.post("/api/rooms", json={
        "kind": "group", "member_ids": ["does-not-exist"]}).status_code == 400
    assert auth_client.post("/api/rooms", json={
        "kind": "group", "member_ids": [], "auto_mode": "weird"}).status_code == 400


def test_room_patch_and_delete(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    room = make_room(auth_client, kind="group", name="討論", member_ids=[a["id"], b["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    r = auth_client.patch(f"/api/rooms/{room['id']}",
                          json={"name": "新名字", "auto_mode": "all",
                                "member_ids": [b["id"]]})
    assert r.status_code == 200
    assert r.json()["room"]["name"] == "新名字"
    assert r.json()["room"]["member_ids"] == [b["id"]]
    assert auth_client.delete(f"/api/rooms/{room['id']}").status_code == 200
    assert auth_client.get(f"/api/rooms/{room['id']}/messages").status_code == 404


# -- messaging -------------------------------------------------------------
def test_direct_chat_reply_end_to_end(auth_client):
    bot = make_bot(auth_client, "Solo")
    fake = FakeProvider(text="收到，我是 Solo。")
    install(auth_client.app, {bot["id"]: fake})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    send(auth_client, room["id"], "你好")
    assert wait_for(lambda: any(m["sender_type"] == "bot" and m["status"] == "done"
                                for m in messages(auth_client, room["id"])))
    msgs = messages(auth_client, room["id"])
    assert msgs[0]["sender_type"] == "user"
    assert msgs[-1]["sender_name"] == "Solo"
    assert msgs[-1]["text"] == "收到，我是 Solo。"
    assert "[使用者]: 你好" in fake.contexts[0].transcript
    assert auth_client.get("/api/bots").json()["bots"][-1]["status"] == "ok"


def test_group_without_mention_stays_silent(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    fa, fb = FakeProvider(text="A 回"), FakeProvider(text="B 回")
    install(auth_client.app, {a["id"]: fa, b["id"]: fb})
    room = make_room(auth_client, kind="group", name="安靜群", member_ids=[a["id"], b["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    send(auth_client, room["id"], "大家好")
    time.sleep(0.6)
    assert [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"] == []
    assert fa.contexts == [] and fb.contexts == []


def test_group_mention_calls_only_that_bot(auth_client):
    a = make_bot(auth_client, "阿明")
    b = make_bot(auth_client, "小美")
    fa, fb = FakeProvider(text="阿明收到"), FakeProvider(text="小美收到")
    install(auth_client.app, {a["id"]: fa, b["id"]: fb})
    room = make_room(auth_client, kind="group", name="點名群", member_ids=[a["id"], b["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    send(auth_client, room["id"], "@小美 你說說看")
    assert wait_for(lambda: any(m["sender_type"] == "bot" for m in messages(auth_client, room["id"])))
    time.sleep(0.3)
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    assert len(bots) == 1 and bots[0]["sender_name"] == "小美"
    assert fb.contexts and not fa.contexts


def test_group_all_mode_sequential_context(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    c = make_bot(auth_client, "C")
    fa, fb, fc = FakeProvider(text="A的意見"), FakeProvider(text="B的意見"), FakeProvider(text="C的意見")
    install(auth_client.app, {a["id"]: fa, b["id"]: fb, c["id"]: fc})
    room = make_room(auth_client, kind="group", name="圓桌", member_ids=[a["id"], b["id"], c["id"]],
                     auto_mode="all", default_bot_id=a["id"])
    send(auth_client, room["id"], "今天吃什麼")

    def three_done():
        return len([m for m in messages(auth_client, room["id"])
                    if m["sender_type"] == "bot" and m["status"] == "done"]) == 3

    assert wait_for(three_done, timeout=8)
    msgs = messages(auth_client, room["id"])
    assert [m["sender_name"] for m in msgs if m["sender_type"] == "bot"] == ["A", "B", "C"]
    # Each later bot sees the earlier replies in the shared transcript.
    assert "[A]: A的意見" in fb.contexts[0].transcript
    assert "[A]: A的意見" in fc.contexts[0].transcript
    assert "[B]: B的意見" in fc.contexts[0].transcript
    # And nobody answers themselves twice.
    assert len(fa.contexts) == 1


def test_group_all_runs_two_rounds_with_full_context(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    c = make_bot(auth_client, "C")
    pa = SequencedProvider([{"text": "A1"}, {"text": "A2"}])
    pb = SequencedProvider([{"text": "B1"}, {"text": "B2"}])
    pc = SequencedProvider([{"text": "C1"}, {"text": "C2"}])
    install(auth_client.app, {a["id"]: pa, b["id"]: pb, c["id"]: pc})
    room = make_room(auth_client, kind="group", name="兩輪討論",
                     member_ids=[a["id"], b["id"], c["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    send(auth_client, room["id"], "@all 這個問題大家討論兩輪")

    def six_done():
        return len([m for m in messages(auth_client, room["id"])
                    if m["sender_type"] == "bot" and m["status"] == "done"]) == 6

    assert wait_for(six_done, timeout=10)
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    assert [m["sender_name"] for m in bots] == ["A", "B", "C", "A", "B", "C"]
    assert [m["text"] for m in bots] == ["A1", "B1", "C1", "A2", "B2", "C2"]
    # Round 2 sees round 1 (and nobody answers twice in a row by mistake).
    assert "[C]: C1" in pa.contexts[1].transcript
    assert "[B]: B1" in pa.contexts[1].transcript
    assert "[A]: A1" in pb.contexts[1].transcript
    # The bot's own earlier words are assistant history; other bots stay user.
    roles = {}
    for msg in pb.contexts[1].messages:
        roles.setdefault(msg["content"], msg["role"])
    assert roles["[B]: B1"] == "assistant"
    assert roles["[A]: A1"] == "user"
    assert roles["[C]: C1"] == "user"


def test_discuss_auto_mode_two_rounds_without_mention(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    pa = SequencedProvider([{"text": "A1"}, {"text": "A2"}])
    pb = SequencedProvider([{"text": "B1"}, {"text": "B2"}])
    install(auth_client.app, {a["id"]: pa, b["id"]: pb})
    room = make_room(auth_client, kind="group", name="自動討論",
                     member_ids=[a["id"], b["id"]],
                     auto_mode="discuss", default_bot_id=a["id"])
    send(auth_client, room["id"], "今天吃什麼")

    def four_done():
        return len([m for m in messages(auth_client, room["id"])
                    if m["sender_type"] == "bot" and m["status"] == "done"]) == 4

    assert wait_for(four_done, timeout=10)
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    assert [m["sender_name"] for m in bots] == ["A", "B", "A", "B"]
    assert "[A]: A1" in pb.contexts[1].transcript


def test_stop_cuts_the_second_round(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    pa = SequencedProvider([{"text": "A1"},
                            {"text": "很長的回覆" * 30, "delay": 0.08, "chunks": 30}])
    pb = SequencedProvider([{"text": "B1"}, {"text": "B2"}])
    install(auth_client.app, {a["id"]: pa, b["id"]: pb})
    room = make_room(auth_client, kind="group", name="可停止",
                     member_ids=[a["id"], b["id"]],
                     auto_mode="discuss", default_bot_id=a["id"])
    send(auth_client, room["id"], "開始")

    def third_started():
        return len([m for m in messages(auth_client, room["id"])
                    if m["sender_type"] == "bot"]) == 3

    assert wait_for(third_started, timeout=8)
    assert auth_client.post(f"/api/rooms/{room['id']}/stop").status_code == 200
    assert wait_for(lambda: any(m["sender_type"] == "bot" and m["status"] == "cancelled"
                                for m in messages(auth_client, room["id"])), timeout=8)
    time.sleep(0.6)
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    # A1, B1, cancelled A2 — the second round's B never starts.
    assert [m["status"] for m in bots] == ["done", "done", "cancelled"]
    assert len(pb.contexts) == 1


def test_discussion_not_truncated_by_max_replies(auth_client):
    # The test settings cap is 8; five members x 2 rounds = 10 must still run.
    names = ["A", "B", "C", "D", "E"]
    created = [make_bot(auth_client, n) for n in names]
    install(auth_client.app, {bot["id"]: FakeProvider(text=bot["name"] + "回") for bot in created})
    room = make_room(auth_client, kind="group", name="五人討論",
                     member_ids=[bot["id"] for bot in created],
                     auto_mode="discuss", default_bot_id=created[0]["id"])
    send(auth_client, room["id"], "@all 每個人都要說")

    def ten_done():
        return len([m for m in messages(auth_client, room["id"])
                    if m["sender_type"] == "bot" and m["status"] == "done"]) == 10

    assert wait_for(ten_done, timeout=12)
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    assert [m["sender_name"] for m in bots] == names * 2


def test_full_history_is_carried_into_the_prompt(auth_client):
    a = make_bot(auth_client, "A")
    fake = FakeProvider(text="收到")
    install(auth_client.app, {a["id"]: fake})
    room = make_room(auth_client, kind="group", name="長上下文", member_ids=[a["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    for i in range(30):
        send(auth_client, room["id"], f"第 {i} 則")
    send(auth_client, room["id"], "@A 請總結")
    assert wait_for(lambda: any(m["sender_type"] == "bot" for m in messages(auth_client, room["id"])))
    transcript = fake.contexts[0].transcript
    assert "[使用者]: 第 0 則" in transcript
    assert "[使用者]: 第 29 則" in transcript
    assert transcript.index("第 0 則") < transcript.index("第 29 則")


def test_room_auto_mode_switch_includes_discuss(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    room = make_room(auth_client, kind="group", name="切換", member_ids=[a["id"], b["id"]],
                     auto_mode="none", default_bot_id=a["id"])
    r = auth_client.patch(f"/api/rooms/{room['id']}", json={"auto_mode": "discuss"})
    assert r.status_code == 200
    assert r.json()["room"]["auto_mode"] == "discuss"
    assert auth_client.get("/api/rooms").json()["rooms"][0]["auto_mode"] == "discuss"
    r = auth_client.patch(f"/api/rooms/{room['id']}", json={"auto_mode": "none"})
    assert r.json()["room"]["auto_mode"] == "none"
    bad = auth_client.patch(f"/api/rooms/{room['id']}", json={"auto_mode": "party"})
    assert bad.status_code == 400


def test_group_default_mode(auth_client):
    a = make_bot(auth_client, "A")
    b = make_bot(auth_client, "B")
    fa, fb = FakeProvider(text="A 回"), FakeProvider(text="B 回")
    install(auth_client.app, {a["id"]: fa, b["id"]: fb})
    room = make_room(auth_client, kind="group", name="預設群", member_ids=[a["id"], b["id"]],
                     auto_mode="default", default_bot_id=b["id"])
    send(auth_client, room["id"], "誰在？")
    assert wait_for(lambda: any(m["sender_type"] == "bot" for m in messages(auth_client, room["id"])))
    bots = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"]
    assert [m["sender_name"] for m in bots] == ["B"]


def test_provider_error_is_visible_and_marks_bot(auth_client):
    bot = make_bot(auth_client, "壞掉的")
    install(auth_client.app, {bot["id"]: FakeProvider(error="Muse Cookie 已失效",
                                                     error_kind="auth")})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    send(auth_client, room["id"], "在嗎")
    assert wait_for(lambda: any(m["status"] == "error" for m in messages(auth_client, room["id"])))
    err = [m for m in messages(auth_client, room["id"]) if m["status"] == "error"][0]
    assert "Cookie 已失效" in err["error"]
    bot_now = [b for b in auth_client.get("/api/bots").json()["bots"] if b["id"] == bot["id"]][0]
    assert bot_now["status"] == "auth"
    assert "Cookie" in bot_now["status_detail"]


def test_stop_cancels_running_reply(auth_client):
    bot = make_bot(auth_client, "慢郎中")
    fake = FakeProvider(text="很長的回覆" * 40, delay=0.08, chunks=40)
    install(auth_client.app, {bot["id"]: fake})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    send(auth_client, room["id"], "開始")
    time.sleep(0.35)
    assert auth_client.post(f"/api/rooms/{room['id']}/stop").status_code == 200
    assert wait_for(lambda: any(m["sender_type"] == "bot" and m["status"] == "cancelled"
                                for m in messages(auth_client, room["id"])))
    assert len(fake.contexts[0].transcript) > 0


def test_unread_counter_and_mark_read(auth_client):
    bot = make_bot(auth_client, "Solo")
    install(auth_client.app, {bot["id"]: FakeProvider(text="新訊息")})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    send(auth_client, room["id"], "hi")
    assert wait_for(lambda: any(m["status"] == "done" for m in messages(auth_client, room["id"])))
    rooms = auth_client.get("/api/rooms").json()["rooms"]
    assert rooms[0]["unread"] == 1
    auth_client.post(f"/api/rooms/{room['id']}/read")
    assert auth_client.get("/api/rooms").json()["rooms"][0]["unread"] == 0


def test_message_pagination(auth_client):
    bot = make_bot(auth_client, "Solo")
    install(auth_client.app, {bot["id"]: FakeProvider(text="ok")})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    for i in range(5):
        send(auth_client, room["id"], f"訊息 {i}")
    page = auth_client.get(f"/api/rooms/{room['id']}/messages?limit=2").json()
    assert len(page["messages"]) == 2
    assert page["has_more"] is True
    older = auth_client.get(
        f"/api/rooms/{room['id']}/messages?limit=2&before_id={page['messages'][0]['id']}").json()
    assert older["messages"][-1]["id"] < page["messages"][0]["id"]


def test_message_validation(auth_client):
    bot = make_bot(auth_client, "Solo")
    install(auth_client.app, {bot["id"]: FakeProvider(text="ok")})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    assert auth_client.post(f"/api/rooms/{room['id']}/messages",
                            json={"text": "   "}).status_code == 400
    assert auth_client.post(f"/api/rooms/{room['id']}/messages",
                            json={"text": "x" * 20001}).status_code == 422
    assert auth_client.post("/api/rooms/nope/messages", json={"text": "hi"}).status_code == 404


# -- event bus -------------------------------------------------------------
@pytest.mark.asyncio
async def test_event_bus_broadcasts():
    bus = EventBus()
    agen = bus.subscribe()
    task = asyncio.create_task(agen.__anext__())
    await asyncio.sleep(0.05)
    bus.publish("message.created", {"message": {"id": 1}})
    event = await asyncio.wait_for(task, timeout=2)
    assert event["event"] == "message.created"
    assert event["data"]["message"]["id"] == 1
    await agen.aclose()


def test_sse_endpoint_requires_auth(client):
    assert client.get("/api/events").status_code == 401


def test_static_files_do_not_leak_source(client):
    for path in ("/../app/main.py", "/..%2fapp%2fmain.py", "/app/main.py",
                 "/static/../main.py"):
        res = client.get(path)
        assert res.status_code in (200, 404)
        assert "FastAPI" not in res.text
        assert "def create_app" not in res.text


# -- stuck replies must not freeze the room (v1.3.1) ------------------------
class HangingProvider:
    """Stops answering: yields nothing and never returns on its own."""

    def __init__(self):
        self.contexts = []

    async def stream(self, ctx):
        self.contexts.append(ctx)
        await asyncio.sleep(3600)
        yield ""  # pragma: no cover


def test_hung_reply_hits_watchdog_and_room_recovers(auth_client):
    """v1.3.0: one reply that never returned held the room lock forever, so
    Muse1 stayed on 「思考中」 and every later message in the room was silently
    never answered (no bot message at all). The watchdog turns that into one
    failed bubble and keeps the room usable."""
    hub = auth_client.app.state.hub
    assert hub.reply_watchdog_seconds() >= auth_client.app.state.settings.muse_reply_timeout + 60
    auth_client.app.state.settings.reply_watchdog_seconds = 0.4

    bot = make_bot(auth_client, "卡住的")
    install(auth_client.app, {bot["id"]: HangingProvider()})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    send(auth_client, room["id"], "開始")
    assert wait_for(lambda: any(m["status"] == "error" for m in messages(auth_client, room["id"])))
    err = [m for m in messages(auth_client, room["id"]) if m["status"] == "error"][0]
    assert err["meta"]["kind"] == "timeout"
    assert "逾時" in err["error"]

    # The next message must be answered instead of queueing behind the stuck turn.
    install(auth_client.app, {bot["id"]: FakeProvider(text="恢復正常")})
    send(auth_client, room["id"], "還在嗎")
    assert wait_for(lambda: any(m["sender_type"] == "bot" and m["status"] == "done"
                                for m in messages(auth_client, room["id"])))
    done = [m for m in messages(auth_client, room["id"])
            if m["sender_type"] == "bot" and m["status"] == "done"][0]
    assert done["text"] == "恢復正常"


def test_group_of_three_discussion_finishes_every_pass(auth_client):
    """The reported setup: 3 members + discuss mode = two passes over all 3."""
    created = [make_bot(auth_client, n) for n in ("Muse1", "Muse2", "Muse3")]
    install(auth_client.app, {b["id"]: SequencedProvider([{"text": f"{b['name']} 的看法"}])
                              for b in created})
    room = make_room(auth_client, kind="group", name="三隻討論",
                     member_ids=[b["id"] for b in created], auto_mode="discuss")
    send(auth_client, room["id"], "重新討論")
    assert wait_for(lambda: len([m for m in messages(auth_client, room["id"])
                                 if m["sender_type"] == "bot"
                                 and m["status"] == "done"]) == 6, timeout=10)
    names = [m["sender_name"] for m in messages(auth_client, room["id"])
             if m["sender_type"] == "bot"]
    assert names == ["Muse1", "Muse2", "Muse3", "Muse1", "Muse2", "Muse3"]
