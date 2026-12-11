"""Shared fixtures: a fully isolated MuseHub instance per test module."""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("MUSEHUB_NO_AUTOAPP", "1")

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

PASSWORD = "test-pin-1234"
SECRET = "unit-test-secret"


def make_settings(tmp_path, **overrides) -> Settings:
    kwargs = dict(
        db_path=str(tmp_path / "hub.db"),
        password=PASSWORD,
        secret=SECRET,
        user_name="使用者",
        muse_reply_timeout=8.0,
        muse_poll_interval=0.2,
        muse_quiet_seconds=0.5,
        api_timeout=8.0,
        history_limit=50,
        max_bot_replies_per_turn=8,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


@pytest.fixture()
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture()
def client(settings):
    app = create_app(settings)
    with TestClient(app) as c:
        yield c
    app.state.registry  # keep reference for clarity


@pytest.fixture()
def auth_client(client):
    r = client.post("/api/login", json={"password": PASSWORD})
    assert r.status_code == 200, r.text
    client.headers.update({"X-MuseHub": "1"})
    return client
