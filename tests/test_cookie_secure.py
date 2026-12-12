"""Session cookie ``Secure`` must follow the request, not the deployment.

A phone opening ``http://192.168.1.23:8080`` over the LAN drops a ``Secure``
cookie silently, which used to leave the login form looping. The same build has
to keep the flag on when it is served over TLS (https://hub.example.com), and
an explicit ``HUB_COOKIE_SECURE=1`` still wins for paranoid deployments.
"""

from contextlib import contextmanager

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

PASSWORD = "test-pin-1234"
LAN = "http://192.168.1.23:8080"


def make_settings(tmp_path, **overrides) -> Settings:
    kwargs = dict(db_path=str(tmp_path / "hub.db"), password=PASSWORD,
                  secret="unit-test-secret", muse_reply_timeout=8.0,
                  api_timeout=8.0)
    kwargs.update(overrides)
    return Settings(**kwargs)


@contextmanager
def lan_client(settings, base_url: str = LAN):
    app = create_app(settings)
    with TestClient(app, base_url=base_url) as client:
        yield client


def _login_cookie(client: TestClient, **kwargs) -> str:
    response = client.post("/api/login", json={"password": PASSWORD}, **kwargs)
    assert response.status_code == 200, response.text
    return response.headers.get("set-cookie", "")


def test_lan_http_login_keeps_the_session(tmp_path):
    with lan_client(make_settings(tmp_path)) as client:
        cookie = _login_cookie(client)
        assert "musehub_session=" in cookie
        assert "secure" not in cookie.lower()
        # the cookie really is stored, so the phone stays logged in
        assert client.get("/api/me").status_code == 200


def test_https_request_gets_a_secure_cookie(tmp_path):
    with lan_client(make_settings(tmp_path), "https://hub.example.com") as client:
        cookie = _login_cookie(client)
        assert "secure" in cookie.lower()
        assert client.get("/api/me").status_code == 200


def test_proxy_forwarded_proto_decides_for_a_plain_http_backend(tmp_path):
    with lan_client(make_settings(tmp_path), "http://127.0.0.1:8080") as client:
        assert "secure" not in _login_cookie(client).lower()
        client.cookies.clear()
        cookie = _login_cookie(client, headers={"X-Forwarded-Proto": "https"})
        assert "secure" in cookie.lower()


def test_explicit_cookie_secure_wins_over_the_request(tmp_path):
    with lan_client(make_settings(tmp_path, cookie_secure=True)) as client:
        assert "secure" in _login_cookie(client).lower()


def test_explicit_cookie_secure_off_means_decide_per_request(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_PUBLIC_URL", "https://hub.example.com")
    with lan_client(make_settings(tmp_path, cookie_secure=False)) as client:
        assert "secure" not in _login_cookie(client).lower()


def test_public_https_url_turns_secure_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_PUBLIC_URL", "https://hub.example.com")
    settings = make_settings(tmp_path)
    assert settings.cookie_secure_effective is True
    with lan_client(settings) as client:
        assert "secure" in _login_cookie(client).lower()


def test_default_settings_leave_it_to_the_request(monkeypatch):
    monkeypatch.delenv("HUB_PUBLIC_URL", raising=False)
    monkeypatch.delenv("HUB_COOKIE_SECURE", raising=False)
    settings = Settings(db_path="/tmp/unused.db", password="x", secret="y")
    assert settings.cookie_secure_effective is False
