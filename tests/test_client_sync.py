"""前端同步：切換區網監聽器、以及視窗／分頁回到前景時，畫面要自己重連並補抓。

v1.4.3 修的兩個缺口（1.4.4 沿用）：

1. `waitForLan()` 在後端從 127.0.0.1 重綁到 0.0.0.0 之後只寫了
   `if (!state.sseOpen) connectSSE();`。舊的 EventSource 在伺服器關掉的瞬間
   不一定已經觸發 `onerror`，於是重連被跳過，重綁期間的訊息也沒補抓。
2. 沒有監聽 `visibilitychange` / `pageshow` / `focus`。WebView2 從系統匣恢復、
   iPhone 從背景或鎖螢幕切回來時，畫面就停在舊內容。

這裡守的是行為的形狀（CI 上沒有 Chromium 也能跑）。實際的瀏覽器驗證見
`tools/check_client_sync.py`（本機手動跑，會開真的伺服器與真的瀏覽器）。
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"


def _js() -> str:
    return (STATIC / "app.js").read_text(encoding="utf-8")


def _body(source: str, name: str) -> str:
    """Return the `{...}` body of the first `function name(` (or `const name =`)."""
    match = re.search(rf"function {re.escape(name)}\s*\(", source)
    if not match:
        match = re.search(rf"(?:const|let)\s+{re.escape(name)}\s*=", source)
    assert match, f"{name} not found in app.js"
    start = source.index("{", match.end())
    depth = 0
    for i in range(start, len(source)):
        ch = source[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start:i + 1]
    raise AssertionError(f"unbalanced braces after {name}")


# --------------------------------------------------------------------------- #
# 設定頁的「測試」不能把 MuseHub 登出（v1.4.9）
# --------------------------------------------------------------------------- #

def test_run_test_button_does_not_treat_upstream_401_as_hub_logout():
    """某個 Muse 帳號 Cookie 失效時測試會回 401；那是上游的 401，
    不能觸發 api() 的 sessionExpiry 登出流程，否則在設定頁一按就被踢回登入頁。"""
    body = _body(_js(), "runTest")
    assert "/api/bots/${botId}/test" in body
    assert "sessionExpiry: false" in body


def test_api_only_shows_login_on_401_when_session_expiry_is_enabled():
    js = _js()
    assert "if (res.status === 401 && sessionExpiry) {" in js


# --------------------------------------------------------------------------- #
# 區網開關：重綁之後一定要重連並補抓
# --------------------------------------------------------------------------- #

def test_wait_for_lan_rebuilds_the_event_stream_even_when_it_looks_open():
    body = _body(_js(), "waitForLan")

    # The old socket is gone either way: no `if (!state.sseOpen)` short circuit.
    assert "if (!state.sseOpen) connectSSE();" not in body
    connect = body.index("connectSSE();")
    assert "sseOpen" not in body[:connect]
    # …and everything that may have arrived while the port was rebinding is re-pulled.
    assert body.index("refreshRooms()") > connect
    assert body.index("refreshBots()") > connect
    assert body.index("refreshCurrentMessages()") > connect


def test_wait_for_lan_stops_before_touching_the_client_while_switching():
    body = _body(_js(), "waitForLan")

    # Still switching → keep polling; a failed switch must not resync either.
    switching = body.index("if (st.switching) continue;")
    assert switching < body.index("connectSSE();")


# --------------------------------------------------------------------------- #
# 回到前景：監聽、節流、重連、補抓
# --------------------------------------------------------------------------- #

def test_foreground_events_are_all_watched():
    js = _js()

    assert "addEventListener('visibilitychange'" in js
    assert "visibilityState === 'visible'" in js
    assert "addEventListener('pageshow'" in js
    assert "addEventListener('focus'" in js


def test_foreground_sync_reconnects_only_an_unhealthy_stream_and_always_refreshes():
    js = _js()
    body = _body(js, "syncForeground")
    healthy = _body(js, "sseHealthy")

    assert "if (!sseHealthy()) connectSSE();" in body
    assert body.count("connectSSE()") == 1
    # No socket at all, closed (readyState 2) or reported down → rebuild.
    assert "state.sseOpen" in healthy and "readyState !== 2" in healthy
    assert "document.visibilityState !== 'visible'" in body
    for fn in ("refreshRooms()", "refreshBots()", "refreshCurrentMessages()"):
        assert fn in body


def test_foreground_sync_is_throttled():
    js = _js()
    match = re.search(r"FOREGROUND_SYNC_MS\s*=\s*(\d+)", js)
    assert match, "no throttle constant"
    assert 1000 <= int(match.group(1)) <= 3000
    assert "now - lastForegroundSync < FOREGROUND_SYNC_MS" in js


def test_foreground_sync_waits_for_a_signed_in_visible_window():
    body = _body(_js(), "syncForeground")

    assert body.index("if (!state.me") < body.index("refreshRooms()")


# --------------------------------------------------------------------------- #
# 重連與重抓不會互相打翻
# --------------------------------------------------------------------------- #

def test_replaced_event_sources_cannot_flip_the_state_back():
    body = _body(_js(), "connectSSE")

    # A late `onopen`/`onerror` from the socket we already closed must not mark the
    # new one as closed (that would stop polling and leave the window frozen).
    assert body.count("if (state.sse !== es) return;") >= 2


def test_messages_are_deduplicated_by_id():
    body = _body(_js(), "handleMessage")

    assert "state.messages.findIndex((m) => m.id === message.id)" in body
    assert "state.messages.push(message)" in body


def test_refresh_current_messages_keeps_the_list_when_nothing_changed():
    body = _body(_js(), "refreshCurrentMessages")

    assert "if (changed) { state.messages = incoming; renderMessages(); }" in body


def test_refresh_current_messages_logs_itself_out_on_a_401():
    body = _body(_js(), "refreshCurrentMessages")

    # `api()` sends the user back to the login screen on 401; a background refresh
    # must not keep hammering the server once the session is gone.
    assert "silent: true" in body


# --------------------------------------------------------------------------- #
# 版號與快取
# --------------------------------------------------------------------------- #

def test_the_version_and_service_worker_cache_moved_on():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    main_py = (ROOT / "app" / "main.py").read_text(encoding="utf-8")

    assert '/static/app.js?v=1.4.9' in html
    assert '/static/styles.css?v=1.4.9' in html
    assert "musehub-v20" in sw
    assert "?v=1.4.3" not in html and "?v=1.4.3" not in sw
    assert 'VERSION = "1.4.9"' in main_py
