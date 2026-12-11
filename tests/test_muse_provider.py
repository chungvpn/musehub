"""MuseProvider against a scripted fake gateway (no muse.ai account needed).

Covers: cookie handling, session creation per room, prompt labelling, baseline
handling so old replies are never mistaken for new ones, polling until the
reply is quiet, and a deleted-session retry.
"""

import asyncio
import json

import pytest

from app.config import Settings
from app.muse import protocol
from app.providers.base import ProviderError, ReplyContext
from app.providers.muse_provider import MuseProvider
from tests.test_proto import FakeGatewayServer, FakeTransport


def mkevents(*, old=None, reply=""):
    """History shape as Muse really sends it: one assistant message whose text
    grows in place (same message_id) across polls."""
    events = []
    if old:
        events.append({"seq": 5, "event_name": "message.assistant",
                       "payload": {"display_text": old, "message_id": "m-old",
                                   "status": "complete"}})
    if reply:
        events.append({"seq": 6, "event_name": "message.assistant",
                       "payload": {"display_text": reply, "message_id": "m-new",
                                   "status": "complete" if reply.endswith("。") else None}})
    return events


class ScriptedGateway:
    """Responder for the fake server; simulates Muse's chat endpoints."""

    def __init__(self):
        self.history_calls = 0
        self.paths = []
        self.bodies = []
        self.new_session_calls = 0

    def __call__(self, path, body):
        self.paths.append(path)
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        self.bodies.append(payload)
        if path.startswith("/session/start"):
            self.new_session_calls += 1
            return 200, {"ok": True, "result": {"session_id": f"sess-{self.new_session_calls}"}}
        if path.startswith("/session/rename"):
            return 200, {"ok": True, "result": {}}
        if path.startswith("/chat/stream"):
            return 200, {"ok": True}
        if path.startswith("/chat/history"):
            self.history_calls += 1
            # First call = baseline (an old reply exists), then the reply grows.
            if self.history_calls == 1:
                events = mkevents(old="先前的舊回覆")
            elif self.history_calls == 2:
                events = mkevents(old="先前的舊回覆", reply="我先想一下")
            else:
                events = mkevents(old="先前的舊回覆", reply="我先想一下。結論：吃拉麵。")
            return 200, {"ok": True, "result": {"chat_events": events}}
        return 404, {"error": "route not found"}


@pytest.fixture()
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "m.db"), password="p", secret="s",
                    muse_reply_timeout=5.0, muse_poll_interval=0.05,
                    muse_quiet_seconds=0.15)


def bot(**over):
    b = {"id": "bot1", "name": "Muse 01", "kind": "muse", "emoji": "🪐",
         "node_id": "node123", "vm_id": "", "muse_session_mode": "per_room",
         "secret": "hatch_sess=abc; hatch_gw=g", "system_prompt": "", "enabled": True}
    b.update(over)
    return b


async def collect(provider, ctx):
    parts = []
    async for chunk in provider.stream(ctx):
        parts.append(chunk)
    return "".join(parts)


@pytest.mark.asyncio
async def test_muse_reply_flow(settings, monkeypatch):
    script = ScriptedGateway()
    server = FakeGatewayServer(responder=script)
    server.start()
    transport = FakeTransport(server)
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm-42"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "access")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "hatch")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: transport)

    saved = {}

    async def save_session(sid):
        saved["sid"] = sid

    b = bot()
    room = {"id": "room-1", "kind": "group", "name": "討論區", "auto_mode": "none"}
    ctx = ReplyContext(bot=b, room=room, user_name="使用者",
                       system_prompt="你是 Muse 01",
                       transcript=("[使用者]: 今天吃什麼？\n\n"
                                   "請以「Muse 01」的身分，回覆上面最後一則訊息。"),
                       messages=[{"role": "user", "content": "[使用者]: 今天吃什麼？"}],
                       session_id=None, save_session=save_session)
    provider = MuseProvider(b, settings)
    text = await collect(provider, ctx)
    await provider.aclose()

    assert text == "我先想一下。結論：吃拉麵。"
    assert saved["sid"] == "sess-1", "每個聊天室要建立自己的 Muse 對話"
    # The transcript we sent carries the labelled speaker prefix.
    stream_body = [x for x in script.bodies if "items" in x][0]
    assert "[使用者]: 今天吃什麼？" in stream_body["items"][0]["text"]
    assert stream_body["session_id"] == "sess-1"
    assert stream_body["node_id"] == "node123"
    # Old replies (seq 5) were below the baseline and never emitted.
    assert "先前的舊回覆" not in text
    assert server.error is None


@pytest.mark.asyncio
async def test_muse_requires_cookies(settings):
    provider = MuseProvider(bot(secret=""), settings)
    ctx = ReplyContext(bot=bot(secret=""), room={"id": "r", "kind": "direct", "name": "r"},
                       user_name="使用者", system_prompt="", transcript="hi",
                       messages=[{"role": "user", "content": "hi"}], session_id=None)
    with pytest.raises(ProviderError) as exc:
        await collect(provider, ctx)
    assert exc.value.kind == "auth"
    assert "Cookie" in str(exc.value)


@pytest.mark.asyncio
async def test_main_chat_mode_never_starts_a_session(settings, monkeypatch):
    script = ScriptedGateway()
    server = FakeGatewayServer(responder=script)
    server.start()
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "a")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "h")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: FakeTransport(server))

    b = bot(muse_session_mode="main")
    ctx = ReplyContext(bot=b, room={"id": "r", "kind": "direct", "name": "私人"},
                       user_name="使用者", system_prompt="", transcript="[使用者]: hi",
                       messages=[{"role": "user", "content": "hi"}], session_id=None)
    provider = MuseProvider(b, settings)
    await collect(provider, ctx)
    await provider.aclose()
    assert script.new_session_calls == 0
    stream_body = [x for x in script.bodies if "items" in x][0]
    assert "session_id" not in stream_body


@pytest.mark.asyncio
async def test_deleted_session_is_recreated(settings, monkeypatch):
    class Deleted(ScriptedGateway):
        def __init__(self):
            super().__init__()
            self.after_send = False

        def __call__(self, path, body):
            try:
                payload = json.loads(body) if body else {}
            except ValueError:
                payload = {}
            if path.startswith("/chat/history"):
                self.paths.append(path)
                if payload.get("session_id") == "sess-deleted" or "sess-deleted" in path:
                    return 404, {"error": "session not found"}
                if not self.after_send:
                    return 200, {"ok": True, "result": {"chat_events": []}}
                self.history_calls += 1
                return 200, {"ok": True, "result": {"chat_events": mkevents(reply="新對話的回覆。")}}
            if path.startswith("/chat/stream"):
                self.after_send = True
            return super().__call__(path, body)

    script = Deleted()
    server = FakeGatewayServer(responder=script)
    server.start()
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "a")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "h")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: FakeTransport(server))

    saved = {}

    async def save_session(sid):
        saved["sid"] = sid

    b = bot()
    ctx = ReplyContext(bot=b, room={"id": "r", "kind": "group", "name": "G"},
                       user_name="使用者", system_prompt="", transcript="[使用者]: hi",
                       messages=[{"role": "user", "content": "hi"}],
                       session_id="sess-deleted", save_session=save_session)
    provider = MuseProvider(b, settings)
    text = await collect(provider, ctx)
    await provider.aclose()
    assert text == "新對話的回覆。"
    assert script.new_session_calls == 1
    assert saved["sid"] == "sess-1"


@pytest.mark.asyncio
async def test_muse_test_connection_reports_vm(settings, monkeypatch):
    script = ScriptedGateway()
    server = FakeGatewayServer(responder=script)
    server.start()
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm-77"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "access")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "hatch")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: FakeTransport(server))

    result = await MuseProvider(bot(), settings).test()
    assert result["ok"] is True
    assert result["info"]["vm_id"] == "vm-77"
    assert "連線成功" in result["detail"]
    assert "hatch_sess" in result["info"]["cookies"], "只回報 cookie 名稱，不回報值"
    assert "abc" not in result["info"]["cookies"]
