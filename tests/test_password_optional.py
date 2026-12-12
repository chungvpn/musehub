"""v1.4.1: 預設沒有登入密碼，密碼改由「設定 → 🔑 登入密碼」專頁設定或修改。

Three states have to stay apart:

* fresh install (no ``HUB_PASSWORD``, no hash in the database) → open;
* a hash the user set from the settings page → the gate, surviving restarts;
* an online deployment with ``HUB_PASSWORD`` in the environment → the same
  strict gate as v1.4.0.
"""

import pytest
from fastapi.testclient import TestClient

import desktop_entry as entry
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.security import (MIN_PASSWORD_LENGTH, PASSWORD_CHANGED_KEY, PASSWORD_HASH_KEY,
                          hash_password, verify_password_hash)

ENV_PASSWORD = "env-pin-1234"
NEW_PASSWORD = "new-pin-9876"


def make_settings(tmp_path, *, password="", name="hub.db"):
    return Settings(db_path=str(tmp_path / name), password=password,
                    secret="unit-secret", user_name="使用者")


def set_password(client, new, confirm=None, current=""):
    return client.post("/api/change-password", json={
        "current_password": current,
        "new_password": new,
        "confirm_password": new if confirm is None else confirm,
    })


# -- fresh install: no password at all -------------------------------------

def test_a_fresh_install_opens_straight_into_the_app(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        state = client.get("/api/login").json()
        assert state["password_enabled"] is False
        assert state["authenticated"] is True
        me = client.get("/api/me")
        assert me.status_code == 200
        body = me.json()
        assert body["password_enabled"] is False
        assert body["password_source"] == "none"
        assert body["min_password_length"] == MIN_PASSWORD_LENGTH
        assert client.get("/api/bots").status_code == 200
        assert client.get("/api/rooms").status_code == 200


def test_a_phone_on_the_lan_also_enters_while_no_password_is_set(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=("192.168.1.23", 51001)) as client:
        assert client.get("/api/me").status_code == 200
        assert client.get("/api/bots").status_code == 200


def test_the_login_page_no_longer_carries_an_auto_password(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        assert "initial_password" not in client.get("/api/login").json()


def test_csrf_header_is_still_required_without_a_password(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        r = client.post("/api/change-password", json={
            "current_password": "", "new_password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD})
        assert r.status_code == 403


# -- setting the first password --------------------------------------------

def test_setting_the_first_password_turns_the_gate_on(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        client.headers.update({"X-MuseHub": "1"})
        r = set_password(client, NEW_PASSWORD)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["password_enabled"] is True
        assert body["password_source"] == "database"
        assert body["password_changed_at"]
        # 同一個瀏覽器拿到新的登入 cookie，不會被立刻踢回登入頁
        me = client.get("/api/me")
        assert me.status_code == 200
        assert me.json()["password_enabled"] is True
        # 雜湊存在資料庫，不是明文
        stored = app.state.db.get_kv(PASSWORD_HASH_KEY)
        assert stored and NEW_PASSWORD not in stored
        assert verify_password_hash(NEW_PASSWORD, stored)
        assert app.state.db.get_kv(PASSWORD_CHANGED_KEY)


def test_after_setting_a_password_other_clients_must_log_in(tmp_path):
    settings = make_settings(tmp_path)
    first = create_app(settings)
    with TestClient(first) as owner:
        owner.headers.update({"X-MuseHub": "1"})
        assert set_password(owner, NEW_PASSWORD).status_code == 200

    # 模擬重開：密碼雜湊留在資料庫裡，關卡還在
    again = create_app(settings)
    with TestClient(again, client=("192.168.1.23", 51002)) as phone:
        assert phone.get("/api/me").status_code == 401
        assert phone.get("/api/bots").status_code == 401
        assert phone.get("/api/login").json()["password_enabled"] is True
        assert phone.post("/api/login", json={"password": "wrong-one"}).status_code == 401
        assert phone.post("/api/login", json={"password": NEW_PASSWORD}).status_code == 200
        assert phone.get("/api/me").status_code == 200


def test_changing_the_password_needs_the_current_one(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers.update({"X-MuseHub": "1"})
        assert set_password(client, NEW_PASSWORD).status_code == 200
        # 少填目前密碼
        r = set_password(client, "third-pin-111")
        assert r.status_code == 400
        # 目前密碼錯
        r = set_password(client, "third-pin-111", current="not-the-password")
        assert r.status_code == 401
        assert "目前密碼" in r.json()["detail"]
        # 正確的目前密碼
        r = set_password(client, "third-pin-111", current=NEW_PASSWORD)
        assert r.status_code == 200, r.text
        client.post("/api/logout")
        assert client.post("/api/login", json={"password": NEW_PASSWORD}).status_code == 401
        assert client.post("/api/login", json={"password": "third-pin-111"}).status_code == 200


@pytest.mark.parametrize("new,confirm,status", [
    (NEW_PASSWORD, "mismatch-pin", 400),
    ("12345", None, 400),
    ("", None, 400),
])
def test_setting_the_first_password_validates_the_form(tmp_path, new, confirm, status):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        client.headers.update({"X-MuseHub": "1"})
        r = set_password(client, new, confirm)
        assert r.status_code == status, r.text
        assert client.get("/api/me").json()["password_enabled"] is False
        assert app.state.db.get_kv(PASSWORD_HASH_KEY) == ""


# -- an online deployment keeps its own gate -------------------------------

def test_an_env_password_still_locks_the_app(tmp_path):
    settings = make_settings(tmp_path, password=ENV_PASSWORD)
    with TestClient(create_app(settings), client=("203.0.113.7", 51003)) as client:
        assert client.get("/api/me").status_code == 401
        state = client.get("/api/login").json()
        assert state["password_enabled"] is True and state["authenticated"] is False
        assert client.post("/api/login", json={"password": ENV_PASSWORD}).status_code == 200
        me = client.get("/api/me").json()
        assert me["password_source"] == "environment"


def test_an_env_password_can_be_replaced_from_the_settings_page(tmp_path):
    settings = make_settings(tmp_path, password=ENV_PASSWORD)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": ENV_PASSWORD}).status_code == 200
        client.headers.update({"X-MuseHub": "1"})
        r = set_password(client, NEW_PASSWORD, current=ENV_PASSWORD)
        assert r.status_code == 200, r.text
        assert r.json()["password_source"] == "database"
        client.post("/api/logout")
        assert client.post("/api/login", json={"password": ENV_PASSWORD}).status_code == 401
        assert client.post("/api/login", json={"password": NEW_PASSWORD}).status_code == 200


# -- banner / desktop startup state ----------------------------------------

def test_password_configured_reads_the_env_and_the_database(tmp_path):
    settings = make_settings(tmp_path)
    assert entry.password_configured(settings) is False

    db = Database(settings.db_path)
    db.set_kv(PASSWORD_HASH_KEY, hash_password(NEW_PASSWORD))
    db.close()
    assert entry.password_configured(settings) is True

    assert entry.password_configured(
        make_settings(tmp_path, password=ENV_PASSWORD, name="other.db")) is True


def test_the_startup_banner_always_mentions_the_password_line(tmp_path):
    off = entry.startup_banner(version="1.4.1", local_url="http://127.0.0.1:8080",
                               lan_url="http://192.168.1.23:8080", data_dir=tmp_path,
                               password_enabled=False)
    on = entry.startup_banner(version="1.4.1", local_url="http://127.0.0.1:8080",
                              lan_url="http://192.168.1.23:8080", data_dir=tmp_path,
                              password_enabled=True)
    # .github/workflows/build-windows.yml 的 smoke test 會檢查這兩件事
    for banner in (off, on):
        assert "已啟動" in banner
        assert "http://127.0.0.1:8080" in banner
        assert "登入密碼" in banner
    assert "未設定" in off and "免密碼" in off
    assert "已設定" in on


# -- settings page markup ---------------------------------------------------

def test_the_settings_header_has_the_password_button_next_to_add_bot(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        html = client.get("/").text
        js = client.get("/static/app.js").text
    assert 'id="btn-add-bot"' in html
    assert 'id="btn-password-page"' in html
    assert "🔑 登入密碼" in html
    # 按鈕緊鄰「新增機器人」：同一個 <header> 裡，且在它前面
    header = html.split('id="btn-settings-close"')[1].split("</header>")[0]
    assert 'id="btn-password-page"' in header
    assert header.index('id="btn-password-page"') < header.index('id="btn-add-bot"')
    # 專頁有自己的表單與返回鍵
    assert 'id="password-screen"' in html
    assert 'id="btn-password-back"' in html
    assert 'id="pw-current-field"' in html
    assert 'id="pw-meta"' in html
    # 舊的設定頁內嵌表單已移除
    assert 'id="security-section"' not in html
    # 前端會呼叫同一支 API，並在免密碼時顯示區網提醒
    assert "/api/change-password" in js
    assert "openPasswordPage" in js
    assert 'id="lan-password-note"' in html
