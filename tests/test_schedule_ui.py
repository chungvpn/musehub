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


# --------------------------------------------------------------------------- #
# v1.4.5：有效區間（每日時段／日期區間）
# --------------------------------------------------------------------------- #
def test_the_form_offers_an_optional_day_and_date_window():
    block = _block()
    assert "有效區間（選填，留空不限）" in block
    # 每日時段用 <input type="time">、日期區間用 <input type="date">。
    for cls in ("sched-win-start", "sched-win-end"):
        assert cls in block
    for cls in ("sched-start-date", "sched-end-date"):
        assert cls in block
    assert "winStart.type = 'time'" in block and "winEnd.type = 'time'" in block
    assert "startDate.type = 'date'" in block and "endDate.type = 'date'" in block
    assert "每日開始時間" in block and "每日結束時間" in block
    assert "開始日期" in block and "結束日期" in block
    assert "21:30～04:00" in block  # 跨夜時段的例子寫在說明裡


def test_the_form_sends_the_window_and_warns_before_the_server_does():
    block = _block()
    for key in ("window_start_hhmm", "window_end_hhmm", "start_date", "end_date"):
        assert f"{key}:" in block, key
    assert "toast('開始與結束時間不可相同')" in block
    assert "toast('結束日期不可早於開始日期')" in block


def test_the_list_says_when_a_schedule_has_finished():
    block = _block()
    assert "s.expired" in block
    assert "'已結束'" in block
    assert "已超過截止日期" in block
    assert "if (s.expired) toggle.hidden = true;" in block
    # 已結束的不再讓 ⏰ 亮小圓點。
    assert "s.enabled && s.next_run_at && !s.expired" in block


def test_the_window_section_keeps_its_shape_on_both_widths():
    css = _css()
    assert ".sched-window {" in css
    assert ".sched-window-row { display: grid; grid-template-columns: 1fr 1fr;" in css
    assert ".sched-window-row input { padding: 9px 10px" in css
    assert "@media (max-width: 380px)" in css


# --------------------------------------------------------------------------- #
# v1.4.6：間隔模式的執行日（每天／上班日／自選星期）
# --------------------------------------------------------------------------- #
def test_the_interval_form_offers_an_execution_day_selector():
    block = _block()
    assert "執行日" in block
    for label in ("每天", "上班日（週一到週五）", "自選星期"):
        assert f"'{label}'" in block, label
    assert "sched-daymode" in block and "sched-daymode-chip" in block
    # 一～日複選，跟「每週指定日」用同一套樣式。
    assert "sched-weekdays sched-int-days" in block
    assert "intDayBoxes" in block
    assert "上班日＝週一到週五" in block


def test_the_execution_day_selector_only_shows_for_intervals():
    block = _block()
    assert "intDayField.classList.toggle('hidden', t !== 'interval');" in block
    assert "intDayWrap.classList.toggle('hidden', intDayMode !== 'custom');" in block
    # 新排程預設「每天」，只有原本就是間隔模式的舊資料才依 weekdays 還原。
    assert "let intDayMode = 'all';" in block
    assert "(s.schedule_type || 'daily') === 'interval' && initialDays.length" in block
    assert "initialDays.join(',') === '1,2,3,4,5' ? 'workdays' : 'custom'" in block


def test_the_form_sends_the_execution_days_and_nothing_stale():
    block = _block()
    assert "function intervalWeekdays()" in block
    assert "if (intDayMode === 'workdays') return [1, 2, 3, 4, 5];" in block
    assert "if (intDayMode === 'all') return [];" in block
    assert "weekdays: type === 'weekly'" in block
    assert ": (type === 'interval' ? intervalWeekdays() : [])," in block
    assert "intDayMode === 'custom'" in block


def test_the_execution_day_selector_fits_a_phone():
    css = _css()
    assert ".sched-daymode {" in css
    assert ".sched-daymode-chip {" in css
    assert ".sched-daymode-chip.on {" in css
    assert "flex-wrap: wrap" in css.split(".sched-daymode {")[1].split("}")[0]


# --------------------------------------------------------------------------- #
# v1.4.7：背景的排程變化不可以自己把彈窗彈出來
# --------------------------------------------------------------------------- #
def test_a_background_schedule_change_never_reopens_the_modal():
    """排程每跑一次伺服器就送 schedules.changed；彈窗關著時不能因此跳出來。

    舊版只看 `$('#modal .sched-list')`，而 closeModal() 沒清掉節點，
    所以清單一關掉就永遠「存在」，排程一觸發就把清單彈回使用者面前。
    """
    js = _js()
    handler = js[js.index("on('schedules.changed'"):]
    handler = handler[:handler.index("});")]
    # 先問彈窗到底開著沒，而不是問 DOM 裡有沒有舊節點。
    assert "if (!modalIsOpen()) return;" in handler
    assert handler.index("modalIsOpen()") < handler.index(".sched-list")
    assert "function modalIsOpen()" in js
    assert "!backdrop.classList.contains('hidden')" in js


def test_closing_the_modal_wipes_its_content():
    js = _js()
    body = js[js.index("function closeModal()"):]
    body = body[:body.index("\n  }")]
    assert "$('#modal').textContent = '';" in body
    # 先關再清，才不會有一瞬間的空彈窗。
    assert body.index("classList.add('hidden')") < body.index("textContent = ''")


def test_the_modal_content_is_discarded_only_where_it_is_rebuilt():
    """closeModal 清空內容是安全的：openModal 本來就先清，每個彈窗都自己重建內容。"""
    js = _js()
    open_body = js[js.index("function openModal(node)"):][:200]
    assert "wrap.textContent = '';" in open_body
    # 沒有任何地方在 closeModal 之後還去讀 #modal 裡面的節點（除了可見性判斷）。
    leftovers = [ln.strip() for ln in js.splitlines()
                 if "$('#modal " in ln and "modalIsOpen" not in ln]
    for line in leftovers:
        assert line.startswith("if (") and ".sched-list" in line, line
