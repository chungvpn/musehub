"""Attachment upload, storage, serving and message wiring (v1.3.0)."""

import base64
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from tests.conftest import PASSWORD, make_settings
from tests.test_api import FakeProvider, install, make_bot, make_room, messages, wait_for

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def upload(client, name="photo.png", data=PNG, mime="image/png"):
    return client.post("/api/uploads", files={"file": (name, data, mime)})


def test_upload_requires_login_and_csrf(client):
    assert upload(client).status_code == 401


def test_upload_requires_the_csrf_header(auth_client):
    r = auth_client.post("/api/uploads", files={"file": ("a.png", PNG, "image/png")},
                         headers={"X-MuseHub": ""})
    assert r.status_code == 403


def test_upload_and_serve_an_image(auth_client):
    r = upload(auth_client)
    assert r.status_code == 200, r.text
    att = r.json()["attachment"]
    assert att["kind"] == "image" and att["mime"] == "image/png"
    assert att["name"] == "photo.png" and att["size"] == len(PNG)
    assert att["url"] == f"/api/media/{att['id']}"
    assert "path" not in att

    served = auth_client.get(att["url"])
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.headers["content-disposition"] == "inline"
    assert served.content == PNG

    dl = auth_client.get(att["url"] + "?download=1")
    assert dl.status_code == 200
    assert dl.headers["content-disposition"].startswith("attachment;")


def test_media_requires_auth(client):
    client.post("/api/login", json={"password": PASSWORD})
    client.headers.update({"X-MuseHub": "1"})
    att = upload(client).json()["attachment"]
    client.cookies.clear()
    assert client.get(att["url"]).status_code == 401


def test_rejects_dangerous_or_fake_files(auth_client):
    exe = upload(auth_client, "setup.exe", b"MZ....", "application/octet-stream")
    assert exe.status_code == 400 and "不允許" in exe.json()["detail"]

    fake = upload(auth_client, "photo.png", b"not really a png", "image/png")
    assert fake.status_code == 400 and "圖片" in fake.json()["detail"]

    unknown = upload(auth_client, "thing.xyz", b"abc", "application/octet-stream")
    assert unknown.status_code == 400 and "不支援" in unknown.json()["detail"]

    empty = upload(auth_client, "empty.txt", b"", "text/plain")
    assert empty.status_code == 400


def test_upload_limit_is_enforced(tmp_path):
    settings = make_settings(tmp_path, max_upload_bytes=1024)
    app = create_app(settings)
    with TestClient(app) as c:
        c.post("/api/login", json={"password": PASSWORD})
        c.headers.update({"X-MuseHub": "1"})
        ok = c.post("/api/uploads", files={"file": ("small.txt", b"x" * 900, "text/plain")})
        assert ok.status_code == 200
        big = c.post("/api/uploads", files={"file": ("big.txt", b"x" * 2000, "text/plain")})
        assert big.status_code == 413
        assert "上限" in big.json()["detail"]


def test_send_message_with_attachment_reaches_the_provider(auth_client):
    bot = make_bot(auth_client, "Solo")
    fake = FakeProvider(text="看到了")
    install(auth_client.app, {bot["id"]: fake})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    att = upload(auth_client).json()["attachment"]

    r = auth_client.post(f"/api/rooms/{room['id']}/messages",
                         json={"text": "這張圖是什麼？", "attachment_ids": [att["id"]]})
    assert r.status_code == 200, r.text
    msg = r.json()["message"]
    assert msg["attachments"][0]["id"] == att["id"]
    assert wait_for(lambda: any(m["sender_type"] == "bot" for m in messages(auth_client, room["id"])))

    ctx = fake.contexts[0]
    assert len(ctx.attachments) == 1
    assert ctx.attachments[0]["id"] == att["id"]
    assert ctx.attachments[0]["path"] and ctx.attachments[0]["path"].endswith(".png")
    assert "[附帶圖片: photo.png]" in ctx.transcript
    assert "這張圖是什麼？" in ctx.transcript


def test_attachment_only_message_is_allowed(auth_client):
    bot = make_bot(auth_client, "Solo")
    install(auth_client.app, {bot["id"]: FakeProvider(text="收到檔案")})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    att = upload(auth_client, "notes.txt", b"hello attachment", "text/plain").json()["attachment"]
    r = auth_client.post(f"/api/rooms/{room['id']}/messages",
                         json={"text": "", "attachment_ids": [att["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["message"]["text"] == ""
    assert r.json()["message"]["attachments"][0]["kind"] == "file"


def test_image_only_reply_is_not_an_error(auth_client):
    class ImageOnly:
        async def stream(self, ctx):
            await ctx.add_attachment(data=PNG, filename="out.png", mime="image/png")
            return
            yield ""  # pragma: no cover

        async def test(self):
            return {"ok": True, "detail": "ok"}

        async def aclose(self):
            return None

    bot = make_bot(auth_client, "畫家")
    install(auth_client.app, {bot["id"]: ImageOnly()})
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    auth_client.post(f"/api/rooms/{room['id']}/messages", json={"text": "畫一張"})
    assert wait_for(lambda: any(m["sender_type"] == "bot" and m["status"] == "done"
                                for m in messages(auth_client, room["id"])))
    reply = [m for m in messages(auth_client, room["id"]) if m["sender_type"] == "bot"][0]
    assert reply["text"] == ""
    assert reply["attachments"][0]["kind"] == "image"
    assert reply["attachments"][0]["url"].startswith("/api/media/")


def test_unknown_attachment_is_rejected(auth_client):
    bot = make_bot(auth_client, "Solo")
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    r = auth_client.post(f"/api/rooms/{room['id']}/messages",
                         json={"text": "hi", "attachment_ids": ["nope"]})
    assert r.status_code == 400
    assert "附件" in r.json()["detail"]


def test_empty_message_is_still_rejected(auth_client):
    bot = make_bot(auth_client, "Solo")
    room = make_room(auth_client, kind="direct", bot_id=bot["id"])
    r = auth_client.post(f"/api/rooms/{room['id']}/messages",
                         json={"text": "   ", "attachment_ids": []})
    assert r.status_code == 400


def test_migration_keeps_old_messages(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT NOT NULL,"
        " sender_type TEXT NOT NULL DEFAULT 'user', bot_id TEXT NOT NULL DEFAULT '',"
        " sender_name TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '',"
        " status TEXT NOT NULL DEFAULT 'done', error TEXT NOT NULL DEFAULT '',"
        " reply_to_id INTEGER, meta TEXT NOT NULL DEFAULT '{}',"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);")
    conn.execute("INSERT INTO messages (room_id, sender_type, text, created_at, updated_at)"
                 " VALUES ('r1','user','舊訊息','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')")
    conn.commit()
    conn.close()

    db = Database(str(path))
    rows = db.list_messages("r1")
    assert rows[0]["text"] == "舊訊息"
    assert rows[0]["attachments"] == []
    # A new attachment row can be written after the migration.
    db.add_attachment(att_id="a1", kind="file", filename="x.txt", mime="text/plain",
                      size=1, path="2026/01/x.txt")
    assert db.get_attachment("a1")["filename"] == "x.txt"
    db.close()


def test_store_refuses_paths_outside_root(tmp_path):
    from app.attachments import AttachmentError, AttachmentStore

    store = AttachmentStore(tmp_path / "uploads")
    saved = store.save_bytes(b"hello", "a.txt", "text/plain")
    assert store.resolve(saved["path"]).read_bytes() == b"hello"
    with pytest.raises(AttachmentError):
        store.resolve("../../etc/passwd")
