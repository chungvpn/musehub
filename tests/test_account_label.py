"""v1.4.9：顯示並記住每個 Muse 槽位登入用的 Email／帳號（account_label）。

- 舊資料庫沒有 account_label 欄位時，啟動自動 ALTER TABLE 補上，舊列預設空字串。
- DB 與 API（POST / PATCH / GET）可讀寫 account_label；它不是密鑰，可以回傳給前端。
- muse-login/verify 成功後，把該次 muse-login/start 的 identifier 自動寫入
  account_label，並推播 bot.updated。
- 前端：設定頁卡片顯示 📧 帳號、編輯彈窗顯示目前綁定帳號並預填，
  表單另有「登入帳號 / Email 備註（選填）」可手動補填或修改。
"""

import sqlite3
from pathlib import Path

import pytest

from app.db import Database

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
HEADER = "hatch_sess=abc123; hatch_gw=gw; datr=d"


def _js() -> str:
    return (STATIC / "app.js").read_text(encoding="utf-8")


def _css() -> str:
    return (STATIC / "styles.css").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# DB：遷移與讀寫
# --------------------------------------------------------------------------- #

def _legacy_db(path: Path) -> None:
    """A pre-1.4.9 database: bots table without account_label."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE bots ("
        " id TEXT PRIMARY KEY, name TEXT NOT NULL, emoji TEXT NOT NULL DEFAULT '🤖',"
        " color TEXT NOT NULL DEFAULT '#6C8CFF', kind TEXT NOT NULL DEFAULT 'muse',"
        " model TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',"
        " system_prompt TEXT NOT NULL DEFAULT '', secret_enc TEXT NOT NULL DEFAULT '',"
        " enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'unconfigured',"
        " status_detail TEXT NOT NULL DEFAULT '', last_checked_at TEXT,"
        " node_id TEXT NOT NULL, vm_id TEXT NOT NULL DEFAULT '',"
        " muse_session_mode TEXT NOT NULL DEFAULT 'per_room',"
        " sort INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT INTO bots (id, name, emoji, color, kind, node_id, created_at)"
        " VALUES ('old-bot-1', '舊槽位', '🪐', '#7C6CFF', 'muse', 'node1',"
        " '2026-12-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()


def test_legacy_database_gets_account_label_column_and_keeps_rows(tmp_path):
    path = tmp_path / "legacy.db"
    _legacy_db(path)

    db = Database(str(path))
    try:
        bots = db.list_bots()
        assert [b["id"] for b in bots] == ["old-bot-1"]
        assert bots[0]["name"] == "舊槽位"
        assert bots[0]["account_label"] == ""

        # New value can be written to the migrated column and read back.
        updated = db.update_bot("old-bot-1", account_label="legacy@example.com")
        assert updated["account_label"] == "legacy@example.com"
        assert db.get_bot("old-bot-1")["account_label"] == "legacy@example.com"
    finally:
        db.close()

    # Re-opening the same file is idempotent and keeps the value.
    again = Database(str(path))
    try:
        assert again.get_bot("old-bot-1")["account_label"] == "legacy@example.com"
    finally:
        again.close()


def test_create_update_and_read_account_label(tmp_path):
    db = Database(str(tmp_path / "hub.db"))
    try:
        bot = db.create_bot(name="Muse 01", account_label="one@example.com")
        assert bot["account_label"] == "one@example.com"

        listed = db.list_bots()
        same = next(b for b in listed if b["id"] == bot["id"])
        assert same["account_label"] == "one@example.com"
        assert "secret_enc" not in same

        updated = db.update_bot(bot["id"], account_label="+886900000000")
        assert updated["account_label"] == "+886900000000"
        assert db.get_bot(bot["id"])["account_label"] == "+886900000000"
        # with_secret=True still carries the label (and the caller is internal).
        assert db.get_bot(bot["id"], with_secret=True)["account_label"] == "+886900000000"

        # Clearing it back to empty is allowed.
        cleared = db.update_bot(bot["id"], account_label="")
        assert cleared["account_label"] == ""
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# API：POST / PATCH / GET
# --------------------------------------------------------------------------- #

def test_api_create_and_patch_account_label(auth_client):
    created = auth_client.post("/api/bots", json={
        "name": "Muse Label", "kind": "muse", "account_label": "  label@example.com  "})
    assert created.status_code == 200, created.text
    bot = created.json()["bot"]
    assert bot["account_label"] == "label@example.com"

    listed = auth_client.get("/api/bots").json()["bots"]
    fresh = next(b for b in listed if b["id"] == bot["id"])
    assert fresh["account_label"] == "label@example.com"

    patched = auth_client.patch(f"/api/bots/{bot['id']}",
                                json={"account_label": " changed@example.com "})
    assert patched.status_code == 200, patched.text
    assert patched.json()["bot"]["account_label"] == "changed@example.com"

    # PATCH without account_label leaves the stored label alone.
    renamed = auth_client.patch(f"/api/bots/{bot['id']}", json={"name": "Muse Label 2"})
    assert renamed.status_code == 200
    assert renamed.json()["bot"]["account_label"] == "changed@example.com"

    # Empty string clears the label.
    cleared = auth_client.patch(f"/api/bots/{bot['id']}", json={"account_label": ""})
    assert cleared.status_code == 200
    assert cleared.json()["bot"]["account_label"] == ""


def test_api_rejects_oversized_account_label(auth_client):
    too_long = "a" * 161
    r = auth_client.post("/api/bots", json={
        "name": "Too Long", "kind": "muse", "account_label": too_long})
    assert r.status_code == 422

    bots = auth_client.get("/api/bots").json()["bots"]
    r = auth_client.patch(f"/api/bots/{bots[0]['id']}", json={"account_label": too_long})
    assert r.status_code == 422


# --------------------------------------------------------------------------- #
# muse-login/verify：自動寫入 account_label
# --------------------------------------------------------------------------- #

class _FakeManager:
    def __init__(self):
        self.verify_result = {
            "header": HEADER,
            "cookies": ["hatch_sess", "hatch_gw", "datr"],
            "bot_id": "",
            "identifier": "muse01@example.com",
        }

    async def start(self, *, bot_id, identifier):
        return {"login_session_id": "sess-1", "step": "code", "message": "已寄出驗證碼。"}

    async def verify(self, *, login_session_id, secret):
        return dict(self.verify_result)

    async def cancel(self, login_session_id=None, *, bot_id=None):
        return 1

    def start_sweeper(self, interval: float = 30.0):
        pass

    async def aclose(self):
        pass


@pytest.fixture()
def fake(auth_client):
    manager = _FakeManager()
    auth_client.app.state.browser_login = manager
    return manager


def _muse_bot(client):
    bots = client.get("/api/bots").json()["bots"]
    return next(b for b in bots if b["kind"] == "muse")


def test_verify_writes_identifier_into_account_label_and_publishes(auth_client, fake):
    bot = _muse_bot(auth_client)
    assert bot["account_label"] == ""
    events = []
    original_publish = auth_client.app.state.bus.publish
    auth_client.app.state.bus.publish = lambda event, data: (
        events.append((event, data)), original_publish(event, data))[1]
    try:
        r = auth_client.post(f"/api/bots/{bot['id']}/muse-login/verify",
                             json={"login_session_id": "sess-1", "secret": "123456"})
    finally:
        auth_client.app.state.bus.publish = original_publish
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["bot"]["account_label"] == "muse01@example.com"

    stored = auth_client.app.state.db.get_bot(bot["id"], with_secret=True)
    assert stored["account_label"] == "muse01@example.com"
    assert auth_client.app.state.security.decrypt(stored["secret_enc"]) == HEADER

    updated_events = [d for (e, d) in events if e == "bot.updated"]
    assert updated_events
    assert updated_events[-1]["bot"]["account_label"] == "muse01@example.com"
    assert "abc123" not in r.text


def test_verify_without_identifier_keeps_existing_label(auth_client, fake):
    bot = _muse_bot(auth_client)
    patched = auth_client.patch(f"/api/bots/{bot['id']}",
                                json={"account_label": "manual@example.com"})
    assert patched.status_code == 200

    fake.verify_result.pop("identifier")
    r = auth_client.post(f"/api/bots/{bot['id']}/muse-login/verify",
                         json={"login_session_id": "sess-1", "secret": "123456"})
    assert r.status_code == 200, r.text
    assert r.json()["bot"]["account_label"] == "manual@example.com"
    stored = auth_client.app.state.db.get_bot(bot["id"])
    assert stored["account_label"] == "manual@example.com"


# --------------------------------------------------------------------------- #
# 前端原始碼檢查
# --------------------------------------------------------------------------- #

def test_bot_card_shows_account_label_in_full():
    js = _js()
    assert "`📧 ${b.account_label}`" in js
    assert "'bot-account'" in js
    css = _css()
    rule = css.split(".bot-card .bot-account {")[1].split("}")[0]
    # 不用 ellipsis／nowrap，長 Email 會換行完整顯示。
    assert "nowrap" not in rule and "ellipsis" not in rule
    assert "overflow-wrap: anywhere" in rule


def test_edit_modal_shows_bound_account_and_prefills_login_input():
    js = _js()
    assert "`目前綁定帳號：${bot.account_label}`" in js
    assert "inputEl('muse-id-input', bot.account_label || ''" in js
    # 手動貼 Cookie 的舊槽位也能補填或修改。
    assert "登入帳號 / Email 備註（選填）" in js
    assert "account-label-input" in js
    assert "account_label: accountInput.value.trim()" in js
    css = _css()
    assert ".muse-login .muse-login-bound {" in css
