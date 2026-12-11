"""API tests for /api/bots/{id}/muse-login/* with a fake login manager.

The real manager drives Chromium; here it is swapped for a small object so the
route logic (auth, CSRF, bot checks, saving the encrypted cookie) is verified.
"""

import pytest

from app.muse.browser_login import BrowserLoginError, BrowserLoginUnavailable

START = "/api/bots/{}/muse-login/start"
VERIFY = "/api/bots/{}/muse-login/verify"
CANCEL = "/api/bots/{}/muse-login/cancel"

HEADER = "hatch_sess=abc123; hatch_gw=gw; datr=d"


class FakeManager:
    def __init__(self):
        self.started = []
        self.verified = []
        self.cancelled = []
        self.start_error = None
        self.verify_error = None
        self.start_result = {"login_session_id": "sess-1", "step": "code",
                            "message": "已寄出驗證碼，請到信箱找出 6 碼數字。"}
        self.verify_result = {"header": HEADER, "cookies": ["hatch_sess", "hatch_gw", "datr"],
                             "bot_id": ""}

    async def start(self, *, bot_id, identifier):
        self.started.append((bot_id, identifier))
        if self.start_error:
            raise self.start_error
        return dict(self.start_result)

    async def verify(self, *, login_session_id, secret):
        self.verified.append((login_session_id, secret))
        if self.verify_error:
            raise self.verify_error
        return dict(self.verify_result)

    async def cancel(self, login_session_id=None, *, bot_id=None):
        self.cancelled.append((login_session_id, bot_id))
        return 1

    def start_sweeper(self, interval: float = 30.0):
        pass

    async def aclose(self):
        pass


@pytest.fixture()
def fake(auth_client):
    manager = FakeManager()
    auth_client.app.state.browser_login = manager
    return manager


def muse_bot(auth_client):
    bots = auth_client.get("/api/bots").json()["bots"]
    return next(b for b in bots if b["kind"] == "muse")


def test_start_requires_login(client):
    r = client.post(START.format("whatever"), json={"identifier": "a@example.com"})
    assert r.status_code == 401


def test_start_requires_csrf_header(auth_client, fake):
    saved = auth_client.headers.pop("X-MuseHub")
    try:
        bot = muse_bot(auth_client)
        r = auth_client.post(START.format(bot["id"]), json={"identifier": "a@example.com"})
        assert r.status_code == 403
    finally:
        auth_client.headers["X-MuseHub"] = saved


def test_start_unknown_bot(auth_client, fake):
    r = auth_client.post(START.format("nope"), json={"identifier": "a@example.com"})
    assert r.status_code == 404


def test_start_rejects_non_muse_bot(auth_client, fake):
    created = auth_client.post("/api/bots", json={
        "name": "GPT", "kind": "openai", "model": "gpt-4o-mini", "secret": "sk-test"})
    assert created.status_code == 200, created.text
    bot_id = created.json()["bot"]["id"]

    r = auth_client.post(START.format(bot_id), json={"identifier": "a@example.com"})
    assert r.status_code == 400
    assert "Muse" in r.json()["detail"]
    assert fake.started == []


def test_start_returns_step_and_message(auth_client, fake):
    bot = muse_bot(auth_client)
    r = auth_client.post(START.format(bot["id"]), json={"identifier": "user@example.com"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["step"] == "code"
    assert body["login_session_id"] == "sess-1"
    assert fake.started == [(bot["id"], "user@example.com")]


def test_start_reports_unavailable_browser(auth_client, fake):
    fake.start_error = BrowserLoginUnavailable()
    bot = muse_bot(auth_client)
    r = auth_client.post(START.format(bot["id"]), json={"identifier": "a@example.com"})
    assert r.status_code == 503
    assert "Playwright" in r.json()["detail"] or "瀏覽器" in r.json()["detail"]


def test_start_reports_page_error(auth_client, fake):
    fake.start_error = BrowserLoginError("找不到登入欄位", kind="page")
    bot = muse_bot(auth_client)
    r = auth_client.post(START.format(bot["id"]), json={"identifier": "a@example.com"})
    assert r.status_code == 400
    assert r.json()["detail"] == "找不到登入欄位"


def test_verify_saves_encrypted_cookie(auth_client, fake):
    bot = muse_bot(auth_client)
    assert bot["has_secret"] is False

    r = auth_client.post(VERIFY.format(bot["id"]),
                         json={"login_session_id": "sess-1", "secret": "123456"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["cookies"] == ["hatch_sess", "hatch_gw", "datr"]
    assert fake.verified == [("sess-1", "123456")]

    app = auth_client.app
    stored = app.state.db.get_bot(bot["id"], with_secret=True)
    assert stored["secret_enc"]
    assert app.state.security.decrypt(stored["secret_enc"]) == HEADER
    assert stored["status"] == "unknown"
    assert "Email" in stored["status_detail"]

    listed = auth_client.get("/api/bots").json()["bots"]
    fresh = next(b for b in listed if b["id"] == bot["id"])
    assert fresh["has_secret"] is True
    assert "secret_enc" not in fresh


def test_verify_response_never_contains_cookie_value(auth_client, fake):
    bot = muse_bot(auth_client)
    r = auth_client.post(VERIFY.format(bot["id"]),
                         json={"login_session_id": "sess-1", "secret": "123456"})
    assert r.status_code == 200
    assert "abc123" not in r.text


def test_verify_reports_wrong_code(auth_client, fake):
    fake.verify_error = BrowserLoginError("驗證碼或密碼可能不正確。", kind="auth")
    bot = muse_bot(auth_client)
    r = auth_client.post(VERIFY.format(bot["id"]),
                         json={"login_session_id": "sess-1", "secret": "000000"})
    assert r.status_code == 400
    assert "不正確" in r.json()["detail"]
    stored = auth_client.app.state.db.get_bot(bot["id"], with_secret=True)
    assert stored["secret_enc"] == ""


def test_verify_requires_secret(auth_client, fake):
    bot = muse_bot(auth_client)
    r = auth_client.post(VERIFY.format(bot["id"]),
                         json={"login_session_id": "sess-1", "secret": ""})
    assert r.status_code == 422
    assert fake.verified == []


def test_verify_rejects_session_of_another_bot(auth_client, fake):
    fake.verify_result = {"header": HEADER, "cookies": ["hatch_sess"], "bot_id": "another"}
    bot = muse_bot(auth_client)
    r = auth_client.post(VERIFY.format(bot["id"]),
                         json={"login_session_id": "sess-1", "secret": "123456"})
    assert r.status_code == 400
    stored = auth_client.app.state.db.get_bot(bot["id"], with_secret=True)
    assert stored["secret_enc"] == ""


def test_cancel_closes_session(auth_client, fake):
    bot = muse_bot(auth_client)
    r = auth_client.post(CANCEL.format(bot["id"]), json={"login_session_id": "sess-1"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "cancelled": 1}
    assert fake.cancelled == [("sess-1", bot["id"])]
