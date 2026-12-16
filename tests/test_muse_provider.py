"""MuseProvider against a scripted fake gateway (no muse.ai account needed).

Covers: cookie handling, session creation per room, prompt labelling, baseline
handling so old replies are never mistaken for new ones, polling until the
reply is quiet, and a deleted-session retry.
"""

import asyncio
import json
import time

import pytest

from app.config import Settings
from app.muse import protocol
from app.providers.base import ProviderError, ReplyContext
from app.providers.muse_provider import (
    IDLE_CLOSE_SECONDS,
    MuseAccount,
    MuseProvider,
    event_resources,
    resource_name,
)
from app.muse.errors import MuseTimeoutError
from tests.test_proto import FakeGatewayServer, FakeTransport

PNG = (b"\x89PNG\r\n\x1a\n" + b"0" * 40)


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
        if path.startswith("/fs/write"):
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


# -- attachments (v1.3.0) --------------------------------------------------
def test_event_resources_reads_generated_media():
    ev = {
        "seq": 9, "event_name": "delta.presentation",
        "payload": {
            "role": "assistant",
            "data": {"images": [{"path": "sandbox://workspace/out/pic.png",
                                 "mime": "image/png", "byte_len": 36}],
                     "videos": [{"variants": {"original":
                                 "https://vm.metaaivm.com/media/raw/workspace/out/clip.mp4"},
                                 "mime": "video/mp4"}]},
            "fallback_text": "![pic](sandbox://workspace/out/pic.png)",
        },
    }
    rows = event_resources(ev)
    paths = {r["path"] for r in rows}
    assert "sandbox://workspace/out/pic.png" in paths
    assert any("/media/raw/workspace/out/clip.mp4" in p for p in paths)
    assert all(r.get("mime") for r in rows)


def test_resource_name_borrows_the_extension_from_the_path():
    assert resource_name({"label": "Generated image"},
                         "sandbox://workspace/out/pic.png") == "Generated image.png"
    assert resource_name({}, "sandbox://workspace/out/pic.png") == "pic.png"


def test_event_resources_ignores_user_uploads():
    ev = {"seq": 3, "event_name": "message.user",
          "payload": {"role": "user",
                      "metadata": {"attachments": [{"path": "workspace/my.png"}]}}}
    assert event_resources(ev) == []


@pytest.mark.asyncio
async def test_muse_sends_images_inline_and_files_to_workspace(settings, monkeypatch, tmp_path):
    script = ScriptedGateway()
    server = FakeGatewayServer(responder=script)
    server.start()
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm-1"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "a")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "h")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: FakeTransport(server))

    image = tmp_path / "cat.png"
    image.write_bytes(PNG)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    b = bot()
    ctx = ReplyContext(bot=b, room={"id": "r", "kind": "direct", "name": "私人"},
                       user_name="使用者", system_prompt="", transcript="[使用者]: 看這個",
                       messages=[{"role": "user", "content": "[使用者]: 看這個"}],
                       session_id=None,
                       attachments=[
                           {"id": "a1", "kind": "image", "name": "cat.png",
                            "mime": "image/png", "path": str(image)},
                           {"id": "a2", "kind": "file", "name": "doc.pdf",
                            "mime": "application/pdf", "path": str(pdf)},
                       ])
    provider = MuseProvider(b, settings)
    await collect(provider, ctx)
    await provider.aclose()

    stream_body = [x for x in script.bodies if "items" in x][0]
    images = [i for i in stream_body["items"] if i.get("type") == "image"]
    assert images and images[0]["mime_type"] == "image/png"
    assert images[0]["data_base64"] == __import__("base64").b64encode(PNG).decode()
    text = [i for i in stream_body["items"] if i.get("type") == "text"][0]["text"]
    assert "[file:application/pdf workspace/uploads/" in text
    assert "doc.pdf" in text

    write = [x for x in script.bodies if x.get("path", "").startswith("workspace/uploads/")
             and "data_base64" in x]
    assert len(write) == 1
    assert write[0]["path"].endswith("doc.pdf")
    assert write[0]["overwrite"] is True and write[0]["create_parent"] is True


@pytest.mark.asyncio
async def test_muse_generated_image_is_downloaded_and_attached(monkeypatch, tmp_path):
    settings = Settings(db_path=str(tmp_path / "m.db"), password="p", secret="s",
                        muse_reply_timeout=3.0, muse_poll_interval=0.05,
                        muse_quiet_seconds=0.15, muse_media_timeout=4.0,
                        muse_media_idle=1.0)

    class MediaGateway:
        def __init__(self):
            self.history_calls = 0
            self.bodies = []

        def __call__(self, path, body):
            payload = {}
            try:
                payload = json.loads(body) if body else {}
            except ValueError:
                pass
            self.bodies.append((path, payload))
            if path.startswith("/media/raw/"):
                return 200, PNG
            if path.startswith("/session/start"):
                return 200, {"ok": True, "result": {"session_id": "sess-1"}}
            if path.startswith("/session/rename"):
                return 200, {"ok": True, "result": {}}
            if path.startswith("/chat/stream"):
                return 200, {"ok": True}
            if path.startswith("/chat/history"):
                self.history_calls += 1
                # The baseline read asks for limit=1 (a GET query string).
                if "limit=1&" in path or path.endswith("limit=1"):
                    return 200, {"ok": True, "result": {"chat_events": []}}
                reply = {"seq": 6, "event_name": "message.assistant",
                         "payload": {"display_text": "畫好了。", "message_id": "m1",
                                     "status": "complete"}}
                if self.history_calls < 3:
                    return 200, {"ok": True, "result": {"chat_events": [reply]}}
                media = {"seq": 9, "event_name": "delta.presentation",
                         "payload": {"role": "assistant", "message_id": "m2",
                                     "data": {"images": [{
                                         "path": "sandbox://workspace/out/pic.png",
                                         "mime": "image/png", "byte_len": len(PNG)}]}}}
                return 200, {"ok": True, "result": {"chat_events": [reply, media]}}
            return 404, {"error": "route not found"}

    script = MediaGateway()
    server = FakeGatewayServer(responder=script)
    server.start()
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "a")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "h")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: FakeTransport(server))

    saved = []

    async def add_attachment(*, data, filename, mime="", kind=None):
        saved.append((filename, mime, data))
        return {"id": "gen", "name": filename, "mime": mime, "size": len(data)}

    b = bot()
    ctx = ReplyContext(bot=b, room={"id": "r", "kind": "direct", "name": "私人"},
                       user_name="使用者", system_prompt="", transcript="[使用者]: 畫一隻猫",
                       messages=[{"role": "user", "content": "[使用者]: 畫一隻猫"}],
                       session_id=None, add_attachment=add_attachment)
    provider = MuseProvider(b, settings)
    text = await collect(provider, ctx)
    assert text == "畫好了。"

    for _ in range(80):
        if saved:
            break
        await asyncio.sleep(0.05)
    await provider.aclose()
    assert saved and saved[0][0] == "pic.png" and saved[0][1] == "image/png"
    assert saved[0][2] == PNG
    assert any(path.startswith("/media/raw/workspace/out/pic.png")
               for path, _ in script.bodies)


# -- idle tunnel handling (regression for the v1.3.0 room freeze) -----------
class _StubGateway:
    """Stands in for protocol.Gateway: no sockets, records close()."""

    made: list = []

    def __init__(self, cookies, *, vm_id=None):
        self.cookies = cookies
        self.vm_id = vm_id
        self.closed = False
        self.calls: list[str] = []
        _StubGateway.made.append(self)

    def call_json(self, method, **kw):
        self.calls.append(method)
        return {"chat_events": []}

    def _open(self, method, **kw):
        self.calls.append(method)
        return 1

    def download_file(self, ref, *, timeout=300.0):
        return b"data"

    def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_idle_tunnel_is_replaced_without_deadlock(settings, monkeypatch):
    """A tunnel idle longer than IDLE_CLOSE_SECONDS must be dropped inline.

    v1.3.0 called ``close()`` from ``_connect()`` while the account lock was
    already held; asyncio.Lock is not reentrant, so the first request after a
    >15 minute pause waited forever on its own lock, the room lock stayed held
    and every later message in that room was never answered.
    """
    _StubGateway.made = []
    monkeypatch.setattr(protocol, "Gateway", _StubGateway)

    acct = MuseAccount({"id": "b1", "vm_id": "vm-1"}, settings)
    acct.cookies = "hatch_sess=abc"
    stale = _StubGateway("c")
    acct.gw = stale
    acct._last_used = time.monotonic() - (IDLE_CLOSE_SECONDS + 5)

    started = time.monotonic()
    result = await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=5)
    elapsed = time.monotonic() - started

    assert result == {"chat_events": []}
    assert elapsed < 3, "閒置重連不該卡住"
    assert stale.closed, "閒置的通道要先關掉"
    assert acct.gw is not stale and acct.gw in _StubGateway.made
    assert not acct._lock.locked()
    await acct.close()


@pytest.mark.asyncio
async def test_idle_tunnel_reconnect_on_send_and_download(settings, monkeypatch):
    """send()/download() take the same locked path, so both must recover too."""
    _StubGateway.made = []
    monkeypatch.setattr(protocol, "Gateway", _StubGateway)

    acct = MuseAccount({"id": "b2", "vm_id": ""}, settings)
    acct.cookies = "hatch_sess=abc"

    for action in ("send", "download"):
        stale = _StubGateway("c")
        acct.gw = stale
        acct._last_used = time.monotonic() - (IDLE_CLOSE_SECONDS + 5)
        if action == "send":
            await asyncio.wait_for(acct.send({"items": []}), timeout=5)
        else:
            assert await asyncio.wait_for(
                acct.download("sandbox://workspace/x.png"), timeout=5) == b"data"
        assert stale.closed, f"{action} 沒有關掉閒置通道"
        assert acct.gw is not stale
        assert not acct._lock.locked()
    await acct.close()


@pytest.mark.asyncio
async def test_fresh_tunnel_is_reused(settings, monkeypatch):
    """The idle rule must not reconnect on every call."""
    _StubGateway.made = []
    monkeypatch.setattr(protocol, "Gateway", _StubGateway)

    acct = MuseAccount({"id": "b3", "vm_id": "vm-9"}, settings)
    acct.cookies = "hatch_sess=abc"
    await acct.call("chat.history", timeout=5)
    first = acct.gw
    await acct.call("chat.history", timeout=5)
    assert acct.gw is first and len(_StubGateway.made) == 1
    await acct.close()
    assert first.closed


@pytest.mark.asyncio
async def test_wait_for_timeout_drops_the_tunnel(settings, monkeypatch):
    """A worker thread that never answers must not be left on the socket."""
    class _SlowGateway(_StubGateway):
        def call_json(self, method, **kw):
            time.sleep(1.0)
            return {}

    _StubGateway.made = []
    monkeypatch.setattr(protocol, "Gateway", _SlowGateway)

    settings = Settings(db_path=settings.db_path, password="p", secret="s",
                        muse_reply_timeout=5.0, muse_poll_interval=0.05,
                        muse_quiet_seconds=0.15)
    acct = MuseAccount({"id": "b4", "vm_id": "vm-1"}, settings)
    acct.cookies = "hatch_sess=abc"
    acct.gw = _SlowGateway("c")
    acct._last_used = time.monotonic()
    with pytest.raises(MuseTimeoutError):
        await acct.call("chat.history", timeout=-4.9)  # wait_for budget 0.1 s
    assert acct.gw is None, "逾時後要丟掉通道，避免舊執行緒搶走新請求的回應"
    assert not acct._lock.locked()


# -- a WebSocket the VM reset mid-conversation (v1.3.2) ---------------------
class _DeadGateway(_StubGateway):
    """A cached tunnel whose socket the VM has already reset."""

    def __init__(self, cookies, *, vm_id=None, fail_on=("chat.history",),
                 exc=None, stage="send"):
        super().__init__(cookies, vm_id=vm_id)
        self.fail_on = set(fail_on)
        self.exc = exc
        self.stage = stage
        self.attempts = 0

    def _fail(self):
        self.attempts += 1
        if self.exc is not None:
            raise self.exc
        from curl_cffi.requests.exceptions import CurlError
        raise CurlError("Failed to WS_SEND, curl: (55) Send failure: "
                        "Connection reset by peer.")

    def call_json(self, method, **kw):
        if method in self.fail_on:
            self._fail()
        return super().call_json(method, **kw)

    def _open(self, method, **kw):
        if method in self.fail_on:
            self._fail()
        return super()._open(method, **kw)


def _scripted_connect(monkeypatch, *, always_dead=False, **dead_kwargs):
    """First Gateway() is dead; after that a healthy one (or always dead)."""
    _StubGateway.made = []

    def factory(cookies, *, vm_id=None):
        if always_dead or not _StubGateway.made:
            return _DeadGateway(cookies, vm_id=vm_id, **dead_kwargs)
        return _StubGateway(cookies, vm_id=vm_id)

    monkeypatch.setattr(protocol, "Gateway", factory)
    return _StubGateway.made


@pytest.mark.asyncio
async def test_ws_send_reset_rebuilds_the_tunnel_for_history(settings, monkeypatch):
    """The 19:19 failure: WS_SEND on a reset socket during chat.history.

    v1.3.1 let the CurlError escape, kept the dead tunnel and every later turn
    of that account failed on the same socket.
    """
    made = _scripted_connect(monkeypatch)
    acct = MuseAccount({"id": "b5", "vm_id": "vm-1"}, settings)
    acct.cookies = "hatch_sess=abc"

    result = await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=5)

    assert result == {"chat_events": []}
    dead, live = made[0], made[1]
    assert dead.attempts == 1 and dead.closed, "斷線的舊通道要關掉"
    assert acct.gw is live and len(made) == 2
    assert not acct._lock.locked()
    await acct.close()


@pytest.mark.asyncio
async def test_ws_send_reset_rebuilds_the_tunnel_for_send(settings, monkeypatch):
    """chat.stream is only written, so failing to send it is safe to repeat."""
    made = _scripted_connect(monkeypatch, fail_on=("chat.stream",))
    acct = MuseAccount({"id": "b6", "vm_id": "vm-2"}, settings)
    acct.cookies = "hatch_sess=abc"

    await asyncio.wait_for(acct.send({"items": [{"type": "text", "text": "hi"}]}),
                           timeout=5)
    assert made[0].closed and acct.gw is made[1] and len(made) == 2
    await acct.close()


@pytest.mark.asyncio
async def test_auth_failure_is_not_retried(settings, monkeypatch):
    """401/403 means expired cookies; reconnecting would only fail again."""
    from app.muse.errors import MuseAuthError
    made = _scripted_connect(monkeypatch, exc=MuseAuthError("Muse Cookie 已失效"))
    acct = MuseAccount({"id": "b7", "vm_id": "vm-3"}, settings)
    acct.cookies = "hatch_sess=abc"

    with pytest.raises(MuseAuthError):
        await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=5)
    assert len(made) == 1, "驗證失敗不該重連重試"


@pytest.mark.asyncio
async def test_non_repeatable_request_is_not_resent_after_response_loss(settings, monkeypatch):
    """A reply lost after session.start was sent must not create a 2nd session."""
    from app.muse.errors import MuseTransportError, MuseUnavailableError
    made = _scripted_connect(
        monkeypatch, fail_on=("session.start",),
        exc=MuseTransportError("與 Muse 的通道連線已中斷。", stage="recv"))
    acct = MuseAccount({"id": "b8", "vm_id": "vm-4"}, settings)
    acct.cookies = "hatch_sess=abc"

    with pytest.raises(MuseUnavailableError) as exc:
        await asyncio.wait_for(acct.call("session.start", timeout=5), timeout=5)
    assert len(made) == 1 and made[0].closed
    assert "CurlError" not in str(exc.value)
    assert "連線" in str(exc.value)


@pytest.mark.asyncio
async def test_repeatable_request_is_resent_after_response_loss(settings, monkeypatch):
    """chat.history is a GET, so a lost reply is simply asked for again."""
    from app.muse.errors import MuseTransportError
    made = _scripted_connect(
        monkeypatch, fail_on=("chat.history",),
        exc=MuseTransportError("與 Muse 的通道連線已中斷。", stage="recv"))
    acct = MuseAccount({"id": "b9", "vm_id": "vm-5"}, settings)
    acct.cookies = "hatch_sess=abc"

    result = await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=5)
    assert result == {"chat_events": []} and len(made) == 2
    await acct.close()


@pytest.mark.asyncio
async def test_final_failure_is_a_chinese_message(settings, monkeypatch):
    """If the retry also fails the UI must not show a raw English CurlError."""
    from app.muse.errors import MuseUnavailableError
    made = _scripted_connect(monkeypatch, always_dead=True)
    acct = MuseAccount({"id": "b10", "vm_id": "vm-6"}, settings)
    acct.cookies = "hatch_sess=abc"

    with pytest.raises(MuseUnavailableError) as exc:
        await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=5)
    message = str(exc.value)
    assert len(made) == 2
    assert all(g.closed for g in made)
    assert "CurlError" not in message and "WS_SEND" not in message
    assert "再送出一次" in message


def test_the_idle_window_is_short_enough_to_avoid_stale_tunnels():
    assert IDLE_CLOSE_SECONDS <= 240


@pytest.mark.asyncio
async def test_vm_restart_502_is_retried_on_the_same_tunnel(settings, monkeypatch):
    """While the VM restarts it answers 502/503; one more try keeps the turn."""
    from app.muse.errors import MuseGatewayError

    class _BusyOnce(_StubGateway):
        def __init__(self, cookies, *, vm_id=None):
            super().__init__(cookies, vm_id=vm_id)
            self.busy = True

        def call_json(self, method, **kw):
            if self.busy:
                self.busy = False
                raise MuseGatewayError("Muse 的 VM 暫時無法使用，請稍後再試。", status=503)
            return super().call_json(method, **kw)

    _StubGateway.made = []
    monkeypatch.setattr(protocol, "Gateway",
                        lambda cookies, vm_id=None: _BusyOnce(cookies, vm_id=vm_id))
    acct = MuseAccount({"id": "b11", "vm_id": "vm-7"}, settings)
    acct.cookies = "hatch_sess=abc"

    result = await asyncio.wait_for(acct.call("chat.history", timeout=5), timeout=10)
    assert result == {"chat_events": []}
    assert len(_StubGateway.made) == 1
    assert not _StubGateway.made[0].closed, "VM 短暫忙碌不需要重建通道"
    await acct.close()


# -- a long reply must not be cut off mid-sentence (v1.4.8) -----------------
def test_only_a_real_terminal_status_finishes_a_reply():
    """``payload.status`` is a string, so ``bool(status)`` marked everything final.

    v1.4.7 used ``bool(payload.get("status"))``: any non-empty string — the
    ``"streaming"`` Muse actually sends while it writes — counted as finished,
    the poll loop then returned after 2 s of silence and the user saw half a
    reply (the text stopped at ``結論：``).
    """
    from app.providers.muse_provider import _is_final_status

    for status in ("streaming", "in_progress", "pending", "generating",
                   "running", "queued", "", None, 0, False, [], {}):
        assert _is_final_status(status) is False, f"{status!r} 不是完成"

    for status in (True, "complete", "completed", "done", "finished", "final",
                   " COMPLETE ", "Completed"):
        assert _is_final_status(status) is True, f"{status!r} 應該是完成"


def test_collect_replies_does_not_treat_streaming_as_final():
    from app.providers.muse_provider import collect_replies

    def reply(seq, text, status):
        return {"seq": seq, "event_name": "message.assistant",
                "payload": {"display_text": text, "message_id": f"m{seq}",
                            "status": status}}

    streaming = collect_replies([reply(6, "結論：", "streaming")], baseline=1)
    assert [(s, t, f) for s, t, f in streaming] == [(6, "結論：", False)]
    done = collect_replies([reply(6, "結論：好了。", "complete")], baseline=1)
    assert done[0][2] is True


def _stream_ctx(ctx_bot=None, **kw):
    b = ctx_bot or bot()
    return ReplyContext(bot=b, room={"id": "r", "kind": "direct", "name": "私人"},
                        user_name="使用者", system_prompt="", transcript="[使用者]: 幫我看訂單",
                        messages=[{"role": "user", "content": "[使用者]: 幫我看訂單"}],
                        session_id=None, **kw)


def _patch_tunnel(monkeypatch, script):
    server = FakeGatewayServer(responder=script)
    server.start()
    transport = FakeTransport(server)
    monkeypatch.setattr(protocol, "fetch_session_info", lambda cookies: {"vm_id": "vm-1"})
    monkeypatch.setattr(protocol, "fetch_access_token", lambda cookies: "a")
    monkeypatch.setattr(protocol, "fetch_hatch_token", lambda c, a, v: "h")
    monkeypatch.setattr(protocol, "WebSocketTransport",
                        lambda url, timeout=20: transport)
    return script, server


class _GrowingReply:
    """Serves ``chat.history`` the way Muse does while it writes a long reply.

    The text grows in place on the same message; between the two halves Muse
    returns the *unchanged* partial text for ``pause`` seconds (thinking, a
    tool call), and only then appends the rest. ``status`` is what Muse sends
    for a message that is still being written — ``"streaming"``.
    """

    def __init__(self, parts, *, status="streaming", pause=0.0, filler=0):
        self.parts = list(parts)
        self.status = status
        self.pause = pause
        self.filler = filler
        self.paths: list[str] = []
        self.limits: list[int] = []
        self.first_part_at: float | None = None
        self.served_first = False
        self.seq = 6

    def _events(self, text, *, final_status=None):
        events = [{"seq": self.seq, "event_name": "message.assistant",
                   "payload": {"display_text": text, "message_id": "m-growth",
                               "status": final_status if final_status is not None
                               else self.status}}]
        # Progress/tool events Muse also writes into the history; they push the
        # assistant message towards the far end of the window.
        for i in range(self.filler):
            events.append({"seq": self.seq + 1 + i, "event_name": "delta.tool",
                           "payload": {"role": "assistant", "note": f"step {i}"}})
        return events

    def __call__(self, path, body):
        self.paths.append(path)
        if path.startswith("/session/start"):
            return 200, {"ok": True, "result": {"session_id": "sess-1"}}
        if path.startswith("/session/rename"):
            return 200, {"ok": True, "result": {}}
        if path.startswith("/chat/stream"):
            return 200, {"ok": True}
        if path.startswith("/chat/history"):
            import re
            m = re.search(r"limit=(\d+)", path)
            limit = int(m.group(1)) if m else 0
            self.limits.append(limit)
            if limit <= 1:            # the baseline read
                return 200, {"ok": True, "result": {"chat_events": []}}
            text = self.parts[0]
            if len(self.parts) > 1:
                now = time.monotonic()
                if not self.served_first:
                    self.served_first = True
                    self.first_part_at = now
                elif now - (self.first_part_at or now) >= self.pause:
                    text = "".join(self.parts)
            events = self._events(text)
            return 200, {"ok": True, "result": {"chat_events": events[-limit:]}}
        return 404, {"error": "route not found"}


@pytest.mark.asyncio
async def test_a_streaming_reply_waits_out_a_mid_reply_pause(monkeypatch, tmp_path):
    """The v1.4.8 bug: Muse pauses >2 s mid-reply and the reply was cut there.

    Muse keeps the message ``status="streaming"`` while it writes, so the pause
    must be measured against ``muse_quiet_seconds``, not the 2 s settle window
    used for a message Muse has marked ``complete``. The poll floor is 0.5 s and
    the quiet floor 2 s, so this is scaled as far down as those allow: settle
    window 0.2 s, pause 0.7 s, quiet 2 s (the default floor). The old
    ``bool(status)`` ended the turn at 0.2 s and dropped the second half.
    """
    from app.providers import muse_provider

    monkeypatch.setattr(muse_provider, "FINAL_SETTLE_SECONDS", 0.2)
    settings = Settings(db_path=str(tmp_path / "m.db"), password="p", secret="s",
                        muse_reply_timeout=15.0, muse_poll_interval=0.05,
                        muse_quiet_seconds=2.0)
    script, _server = _patch_tunnel(monkeypatch, None)
    script = _GrowingReply(["我先看了一下你的三筆訂單，結論：",
                            "全部都在路上，明天下午到貨。"], pause=0.7)
    _server.responder = script

    provider = MuseProvider(bot(), settings)
    text = await collect(provider, _stream_ctx())
    await provider.aclose()

    assert text == "我先看了一下你的三筆訂單，結論：全部都在路上，明天下午到貨。", \
        "Muse 中途停頓不該把回覆截斷在「結論：」"
    assert _server.error is None


@pytest.mark.asyncio
async def test_a_completed_reply_still_finishes_quickly(monkeypatch, tmp_path):
    """``status="complete"`` must not wait the whole 30 s quiet window."""
    from app.providers import muse_provider

    monkeypatch.setattr(muse_provider, "FINAL_SETTLE_SECONDS", 0.2)
    settings = Settings(db_path=str(tmp_path / "m.db"), password="p", secret="s",
                        muse_reply_timeout=10.0, muse_poll_interval=0.05,
                        muse_quiet_seconds=3.0)          # a long quiet window
    script = _GrowingReply(["好了，全部都在路上。"], status="complete")
    _patch_tunnel(monkeypatch, script)

    provider = MuseProvider(bot(), settings)
    started = time.monotonic()
    text = await collect(provider, _stream_ctx())
    elapsed = time.monotonic() - started
    await provider.aclose()

    assert text == "好了，全部都在路上。"
    assert elapsed < 1.5, f"完整的回覆不該等滿安靜視窗（花了 {elapsed:.2f}s）"


@pytest.mark.asyncio
async def test_a_reply_survives_many_progress_events_in_the_window(monkeypatch, tmp_path):
    """A 15-event window lost the assistant message behind tool/progress events."""
    settings = Settings(db_path=str(tmp_path / "m.db"), password="p", secret="s",
                        muse_reply_timeout=8.0, muse_poll_interval=0.05,
                        muse_quiet_seconds=0.4)
    script = _GrowingReply(["第一段。第二段。第三段。結論：全部都在路上。"], filler=40)
    _patch_tunnel(monkeypatch, script)

    provider = MuseProvider(bot(), settings)
    text = await collect(provider, _stream_ctx())
    await provider.aclose()

    assert text == "第一段。第二段。第三段。結論：全部都在路上。"
    assert 15 not in script.limits, "輪詢要看 50 則事件，15 則會把回覆擠出窗外"
    assert all(limit >= 50 or limit <= 1 for limit in script.limits), script.limits


def test_the_default_quiet_window_covers_a_long_muse_pause(monkeypatch, tmp_path):
    """The 6 s default cut replies whose Muse pause was longer than 6 s."""
    from app.config import Settings as S

    assert S(db_path=str(tmp_path / "x.db")).muse_quiet_seconds >= 30.0

    monkeypatch.setenv("MUSEHUB_DB", str(tmp_path / "env.db"))
    monkeypatch.setenv("HUB_ALLOW_NO_PASSWORD", "1")
    monkeypatch.delenv("HUB_PASSWORD", raising=False)
    monkeypatch.delenv("MUSE_QUIET_SECONDS", raising=False)
    assert S.from_env().muse_quiet_seconds >= 30.0

    monkeypatch.setenv("MUSE_QUIET_SECONDS", "12")
    assert S.from_env().muse_quiet_seconds == 12.0, "設定檔的值仍然可以覆蓋預設"
