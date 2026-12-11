"""Changing the login password from the settings screen.

The stored password hash lives in the SQLite kv table and wins over the
HUB_PASSWORD from the environment, so a change survives a container rebuild.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.security import (MIN_PASSWORD_LENGTH, PASSWORD_CHANGED_KEY, PASSWORD_HASH_KEY,
                          Security, hash_password, verify_password_hash)

# Must match PASSWORD in conftest.py (the fixture's HUB_PASSWORD).
PASSWORD = "test-pin-1234"
NEW_PASSWORD = "new-pin-9876"


# -- helpers ---------------------------------------------------------------
def login(client, password):
    return client.post("/api/login", json={"password": password})


def change(client, current, new, confirm=None):
    return client.post("/api/change-password", json={
        "current_password": current,
        "new_password": new,
        "confirm_password": new if confirm is None else confirm,
    })


# -- hashing ---------------------------------------------------------------
def test_password_hash_roundtrip():
    stored = hash_password("s3cret-pin", iterations=10_000)
    assert stored.startswith("pbkdf2_sha256$10000$")
    assert verify_password_hash("s3cret-pin", stored)
    assert not verify_password_hash("s3cret-pi", stored)
    assert not verify_password_hash("", stored)


def test_password_hash_uses_random_salt():
    a = hash_password("same-pin", iterations=10_000)
    b = hash_password("same-pin", iterations=10_000)
    assert a != b
    assert verify_password_hash("same-pin", a)
    assert verify_password_hash("same-pin", b)


@pytest.mark.parametrize("stored", [
    "", "plaintext", "pbkdf2_sha256$abc$x$y", "md5$10000$x$y",
    "pbkdf2_sha256$10000$notb64$notb64", "pbkdf2_sha256$999999999$x$y",
])
def test_malformed_hash_never_matches(stored):
    assert not verify_password_hash("anything", stored)


def test_security_uses_store_override():
    class Store:
        def __init__(self):
            self.data = {}

        def get_kv(self, key, default=""):
            return self.data.get(key, default)

        def set_kv(self, key, value):
            self.data[key] = value

    store = Store()
    s = Security("env-pin", "secret", store=store)
    assert s.password_source == "environment"
    assert s.check_password("env-pin")
    changed_at = s.change_password("env-pin", "db-pin-123")
    assert changed_at and s.password_source == "database"
    assert s.check_password("db-pin-123")
    assert not s.check_password("env-pin")
    assert store.data[PASSWORD_CHANGED_KEY] == changed_at
    assert "db-pin-123" not in store.data[PASSWORD_HASH_KEY]

    # A second Security built from the same environment still prefers the DB.
    other = Security("env-pin", "secret", store=store)
    assert other.check_password("db-pin-123")
    assert not other.check_password("env-pin")


def test_security_change_password_rejects_wrong_and_short():
    class Store:
        def __init__(self):
            self.data = {}

        def get_kv(self, key, default=""):
            return self.data.get(key, default)

        def set_kv(self, key, value):
            self.data[key] = value

    s = Security("env-pin", "secret", store=Store())
    with pytest.raises(ValueError):
        s.change_password("wrong", "another-pin")
    with pytest.raises(ValueError):
        s.change_password("env-pin", "123")
    assert s.password_source == "environment"


# -- API ------------------------------------------------------------------
def test_me_reports_environment_password_initially(auth_client):
    body = auth_client.get("/api/me").json()
    assert body["password_source"] == "environment"
    assert body["password_changed_at"] == ""
    assert body["min_password_length"] == MIN_PASSWORD_LENGTH


def test_change_password_requires_login(client):
    r = change(client, PASSWORD, NEW_PASSWORD)
    assert r.status_code == 401


def test_change_password_requires_csrf_header(client):
    assert login(client, PASSWORD).status_code == 200
    # No X-MuseHub header, as the browser would send from another site.
    r = client.post("/api/change-password", json={
        "current_password": PASSWORD, "new_password": NEW_PASSWORD,
        "confirm_password": NEW_PASSWORD})
    assert r.status_code == 403


def test_change_password_then_old_password_fails(auth_client):
    r = change(auth_client, PASSWORD, NEW_PASSWORD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["password_source"] == "database"
    assert body["password_changed_at"]

    me = auth_client.get("/api/me").json()
    assert me["password_source"] == "database"

    assert auth_client.post("/api/logout").status_code == 200
    assert login(auth_client, PASSWORD).status_code == 401
    assert login(auth_client, NEW_PASSWORD).status_code == 200
    assert auth_client.get("/api/me").status_code == 200


def test_change_password_wrong_current_is_rejected(auth_client):
    r = change(auth_client, "not-the-password", NEW_PASSWORD)
    assert r.status_code == 401
    assert "目前密碼" in r.json()["detail"]
    # Nothing changed.
    assert auth_client.get("/api/me").json()["password_source"] == "environment"
    assert auth_client.post("/api/logout").status_code == 200
    assert login(auth_client, PASSWORD).status_code == 200
    assert login(auth_client, NEW_PASSWORD).status_code == 401


@pytest.mark.parametrize("current,new,confirm,status", [
    (PASSWORD, NEW_PASSWORD, "mismatch-pin", 400),
    (PASSWORD, "12345", None, 400),
    (PASSWORD, "", None, 400),
    (PASSWORD, PASSWORD, None, 400),
])
def test_change_password_validation(auth_client, current, new, confirm, status):
    r = change(auth_client, current, new, confirm)
    assert r.status_code == status, r.text
    assert auth_client.get("/api/me").json()["password_source"] == "environment"


def test_changed_password_survives_restart(settings):
    app1 = create_app(settings)
    with TestClient(app1) as c1:
        assert login(c1, PASSWORD).status_code == 200
        c1.headers.update({"X-MuseHub": "1"})
        assert change(c1, PASSWORD, NEW_PASSWORD).status_code == 200

    app2 = create_app(settings)
    with TestClient(app2) as c2:
        assert login(c2, PASSWORD).status_code == 401
        assert login(c2, NEW_PASSWORD).status_code == 200
        c2.headers.update({"X-MuseHub": "1"})
        assert c2.get("/api/me").json()["password_source"] == "database"
        # And the second app can change it again.
        assert change(c2, NEW_PASSWORD, "third-pin-111").status_code == 200
        assert c2.post("/api/logout").status_code == 200
        assert login(c2, NEW_PASSWORD).status_code == 401
        assert login(c2, "third-pin-111").status_code == 200


def test_password_is_stored_hashed_in_database(auth_client):
    """The plaintext new password never reaches the kv table."""
    assert change(auth_client, PASSWORD, NEW_PASSWORD).status_code == 200
    db = auth_client.app.state.db
    stored = db.get_kv(PASSWORD_HASH_KEY)
    assert stored and NEW_PASSWORD not in stored and PASSWORD not in stored
    assert verify_password_hash(NEW_PASSWORD, stored)
    assert db.get_kv(PASSWORD_CHANGED_KEY)


def test_settings_page_has_password_form(auth_client):
    html = auth_client.get("/").text
    for snippet in ('id="password-form"', 'id="pw-current"', 'id="pw-new"',
                    'id="pw-confirm"', 'id="pw-submit"', "修改登入密碼"):
        assert snippet in html, snippet
    js = auth_client.get("/static/app.js").text
    assert "/api/change-password" in js
