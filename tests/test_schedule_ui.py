"""定時討論的前端接線，用原始碼檢查（CI 沒有 Chromium，也不跑得動 pywebview）。

`tools/check_schedules.py` 才是真的點過一輪的版本；這裡把同一件事固定成測試：
⏰ 按鈕在聊天室標頭、進出三個 API、錯誤一律走短提示（≤ 45 字）且細節留給
`data/musehub.log`。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"


def _js() -> str:
    return (STATIC / "app.js").read_text(encoding="utf-8")


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _css() -> str:
    return (STATIC / "styles.css").read_text(encoding="utf-8")


def _block() -> str:
    js = _js()
    start = js.index("/* ---------------- 定時討論 ---------------- */")
    end = js.index("/* ---------------- modal plumbing ---------------- */")
    assert start < end
    return js[start:end]


def test_the_clock_button_sits_in_the_room_header():
    html = _html()
    start = html.index('class="chat-head-actions"')
    head = html[start:start + 600]
    assert 'id="btn-schedule"' in head
    assert "⏰" in head
    assert 'aria-label="定時討論"' in head


def test_the_schedule_ui_talks_to_the_three_endpoints():
    block = _block()
    assert "/api/rooms/${roomId}/schedules" in block
    assert "/api/rooms/${room.id}/schedules" in block
    assert "/api/schedules/${s.id}`" in block
    assert "/api/schedules/${s.id}/run" in block
    assert "enabled: !s.enabled" in block
    assert "schedule_type" in block and "weekdays" in block and "interval_minutes" in block


def test_the_ui_refreshes_when_the_scheduler_changes_something():
    js = _js()
    assert "on('schedules.changed'" in js
    assert "refreshScheduleBadge()" in js
    # 開房間時先抓一次，才知道 ⏰ 要不要亮小圓點。
    assert js.count("refreshScheduleBadge()") >= 4
    assert "icon-btn has-schedules" not in js  # class toggled, never hard-coded


def test_the_button_opens_the_list_and_the_list_opens_the_form():
    js = _js()
    assert "$('#btn-schedule').addEventListener('click', openSchedules)" in js
    assert "add.addEventListener('click', () => openScheduleForm(null))" in js
    assert "edit.addEventListener('click', () => openScheduleForm(s))" in js
    assert "if (!confirm('確定刪除這個定時討論？')) return;" in js


def test_schedule_errors_are_one_short_line():
    block = _block()
    literals = re.findall(r"'([^'\n]*)'", block)
    complaints = [s for s in literals if any(k in s for k in ("失敗", "錯誤", "請", "無法", "讀不到"))]
    assert complaints, "the schedule block should have user-facing messages"
    for text in complaints:
        assert len(text) <= 45, f"too long for the chat header: {text}"
    # Every schedule request is silent: the raw server text stays in the log.
    for call in re.findall(r"api\(`[^`]*`[^)]*\)", block):
        assert "silent: true" in call, call


def test_the_list_shows_what_the_scheduler_will_do():
    block = _block()
    for bit in ("s.summary", "s.next_run_at", "s.last_status", "s.last_error", "s.last_run_at"):
        assert bit in block
    assert "'今天 '" in block or "今天 ${hm}" in block
    assert "執行中" in block and "上次略過" in block


def test_the_modal_is_mobile_friendly():
    css = _css()
    assert ".sched-row" in css and ".sched-acts" in css
    assert ".sched-weekdays label" in css
    assert "-webkit-line-clamp: 2" in css  # a long prompt never blows up the sheet
    assert ".icon-btn.has-schedules::after" in css
