import time

import pytest

from app.security import SESSION_COOKIE, Security


def test_password_is_constant_time_compare():
    s = Security("abc", "secret")
    assert s.check_password("abc")
    assert not s.check_password("abd")
    assert not s.check_password("")


def test_session_roundtrip_and_expiry():
    s = Security("pw", "secret", session_days=1)
    token = s.issue_session()
    assert s.verify_session(token)
    assert not s.verify_session(token + "x")
    assert not s.verify_session("garbage")
    assert not s.verify_session(None)

    other = Security("pw", "different-secret")
    assert not other.verify_session(token), "签名必须绑定 secret"


def test_expired_session_rejected(monkeypatch):
    s = Security("pw", "secret", session_days=1)
    token = s.issue_session()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3 * 86400)
    assert not s.verify_session(token)


def test_secret_encryption_roundtrip():
    s = Security("pw", "secret")
    blob = s.encrypt("hatch_sess=abc; datr=xyz")
    assert blob and "hatch_sess" not in blob
    assert s.decrypt(blob) == "hatch_sess=abc; datr=xyz"
    assert s.decrypt("not-a-token") == ""
    assert s.encrypt("") == ""


def test_rate_limiter():
    s = Security("pw", "secret")
    for _ in range(3):
        s.note_failure("1.2.3.4")
    assert s.rate_limited("1.2.3.4", limit=3)
    assert not s.rate_limited("5.6.7.8", limit=3)
    s.clear_failures("1.2.3.4")
    assert not s.rate_limited("1.2.3.4", limit=3)


def test_cookie_name_constant():
    assert SESSION_COOKIE == "musehub_session"
