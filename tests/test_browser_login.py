"""Unit tests for the headless muse.ai login manager (no real browser).

A tiny fake of the Playwright Page/Context API stands in for Chromium, so the
two-phase flow, cookie extraction, cancel and TTL cleanup are all exercised
without a network connection.
"""

import asyncio
import pathlib
import re

import pytest

from app.muse import browser_login as bl
from app.muse.browser_login import (
    CODE_SELECTORS,
    CONTINUE_SELECTORS,
    IDENTIFIER_SELECTORS,
    PASSWORD_SELECTORS,
    BrowserLoginError,
    BrowserLoginManager,
    BrowserLoginUnavailable,
    _default_loader,
    cookie_header_from,
)

IDENT = IDENTIFIER_SELECTORS[0]
CONTINUE = CONTINUE_SELECTORS[0]
CODE = CODE_SELECTORS[0]
PASSWORD = PASSWORD_SELECTORS[0]

FAST = {
    "page_load_ms": 500,
    "networkidle_ms": 5,
    "hydrate_ms": 1,
    "refill_pause_ms": 1,
    "identifier_ms": 60,
    "continue_click_ms": 60,
    "retry_step_ms": 20,
    "retry_click_ms": 20,
    "nudge_step_ms": 5,
    "step_ms": 60,
    "code_choice_ms": 30,
    "code_choice_step_ms": 30,
    "submit_click_ms": 30,
    "cookie_wait_s": 0.15,
    "poll_ms": 20,
}


class FakeLocator:
    def __init__(self, page, selector, index=None):
        self.page = page
        self.selector = selector
        self.index = index

    @property
    def first(self):
        return FakeLocator(self.page, self.selector)

    def nth(self, index):
        return FakeLocator(self.page, self.selector, index)

    async def count(self):
        if self.selector == self.page.boxes_selector:
            return self.page.boxes
        if self.selector == CODE and self.page.boxes > 0:
            return 1
        return 1 if self.selector in self.page.visible else 0

    async def is_visible(self):
        if self.selector == self.page.boxes_selector:
            return self.page.boxes > 0
        if self.selector == CODE and self.page.boxes > 0:
            return True
        return self.selector in self.page.visible

    async def click(self, timeout=None):
        self.page.handle_click(self.selector)

    async def fill(self, value):
        self.page.fills.append((self.selector, self.index, value))
        self.page.values[(self.selector, self.index)] = value
        if self.selector in self.page.clear_once:
            # React hydration takes the field over and wipes what was typed.
            self.page.clear_once.discard(self.selector)
            self.page.values[(self.selector, self.index)] = ""

    async def press_sequentially(self, value, timeout=None):
        await self.fill(value)

    async def input_value(self, timeout=None):
        return self.page.values.get((self.selector, self.index), "")

    async def press(self, key):
        self.page.presses.append((self.selector, key))

    async def inner_text(self, timeout=None):
        return self.page.body_text


class FakePage:
    boxes_selector = 'input[inputmode="numeric"], input[aria-label*="digit" i]'

    def __init__(self):
        self.url = ""
        self.visible = set()
        self.transitions = {}
        self.boxes_after = {}
        self.boxes = 0
        self.fills = []
        self.clicks = []
        self.presses = []
        self.body_text = ""
        self.fail_goto = None
        self.values = {}
        self.clear_once = set()
        self.swallow_first = set()
        self.load_states = []
        self.goto_kwargs = None

    def handle_click(self, selector):
        self.clicks.append(selector)
        if selector in self.swallow_first:
            # The click lands before React attached its handler: nothing happens.
            self.swallow_first.discard(selector)
            return
        if selector in self.boxes_after:
            self.boxes = self.boxes_after[selector]
            self.visible = set()
            return
        follow = self.transitions.get(selector)
        if follow is not None:
            self.visible = set(follow)

    def locator(self, selector):
        return FakeLocator(self, selector)

    async def goto(self, url, wait_until=None, timeout=None):
        if self.fail_goto:
            raise RuntimeError(self.fail_goto)
        self.url = url
        self.goto_kwargs = {"wait_until": wait_until, "timeout": timeout}
        self.visible = {IDENT, CONTINUE}

    async def wait_for_load_state(self, state, timeout=None):
        self.load_states.append(state)


class FakeContext:
    def __init__(self, page, cookies=None):
        self.page = page
        self.closed = False
        self.cookies_value = list(cookies or [])
        self.cookie_urls = None
        self.init_scripts = []

    async def add_init_script(self, script):
        self.init_scripts.append(script)

    async def new_page(self):
        return self.page

    async def cookies(self, urls=None):
        self.cookie_urls = urls
        return list(self.cookies_value)

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, context):
        self.context = context
        self.kwargs = None
        self.closed = False
        self.connected = True

    async def new_context(self, **kwargs):
        self.kwargs = kwargs
        return self.context

    def is_connected(self):
        return self.connected

    async def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, browser):
        self.browser = browser
        self.launch_kwargs = None
        self.stopped = False

        class _Chromium:
            def __init__(self, outer):
                self.outer = outer

            async def launch(self, **kwargs):
                self.outer.launch_kwargs = kwargs
                return self.outer.browser

        self.chromium = _Chromium(self)

    async def stop(self):
        self.stopped = True


class FakeFactory:
    def __init__(self, playwright=None, error=None):
        self.playwright = playwright
        self.error = error

    async def start(self):
        if self.error:
            raise self.error
        return self.playwright


@pytest.fixture(autouse=True)
def _pretend_linux(monkeypatch):
    """Pin the UA decision so these fakes behave the same on every runner.

    The fakes never launch a browser, so the host OS should not decide which
    branch is under test — CI runs the suite on Windows, the dev box on Linux.
    """
    monkeypatch.setattr(bl, "_PLATFORM_IS_WINDOWS", False)


def build(page=None, cookies=None, **timeouts):
    page = page or FakePage()
    context = FakeContext(page, cookies)
    browser = FakeBrowser(context)
    pw = FakePlaywright(browser)
    loader = lambda: FakeFactory(pw)  # noqa: E731
    opts = dict(FAST)
    opts.update(timeouts)
    manager = BrowserLoginManager(ttl_seconds=60, playwright_loader=loader, timeouts=opts)
    return manager, page, context, browser, pw


COOKIES = [
    {"name": "hatch_sess", "value": "sess-abc", "domain": ".muse.ai"},
    {"name": "hatch_gw", "value": "gw-1", "domain": ".muse.ai"},
    {"name": "datr", "value": "d-42", "domain": "muse.ai"},
    {"name": "other", "value": "nope", "domain": "example.com"},
]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def test_cookie_header_only_muse_and_deduped():
    header = cookie_header_from(COOKIES + [{"name": "datr", "value": "second", "domain": ".muse.ai"}])
    assert header == "hatch_sess=sess-abc; hatch_gw=gw-1; datr=d-42"
    assert cookie_header_from([]) == ""


# --------------------------------------------------------------------------- #
# phase 1: identifier → step
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_start_detects_code_step():
    manager, page, context, browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}

    result = await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert result["step"] == "code"
    assert result["login_session_id"]
    assert "驗證碼" in result["message"]
    assert (IDENT, None, "someone@example.com") in page.fills
    assert CONTINUE in page.clicks
    assert manager.active_count() == 1
    # isolated context was created with its own viewport / UA / locale
    assert browser.kwargs["locale"] == "zh-TW"
    # This machine is Linux: Playwright's own Chromium announces
    # "HeadlessChrome", so the plain Linux string is used here instead.
    assert "X11; Linux" in browser.kwargs["user_agent"]
    assert "--no-sandbox" in _pw.launch_kwargs["args"]
    assert "--disable-dev-shm-usage" in _pw.launch_kwargs["args"]


@pytest.mark.asyncio
async def test_start_detects_password_step():
    manager, page, _context, _browser, _pw = build()
    page.transitions[CONTINUE] = {PASSWORD}

    result = await manager.start(bot_id="bot1", identifier="+886900000000")

    assert result["step"] == "password"
    assert "密碼" in result["message"]


# --------------------------------------------------------------------------- #
# v1.4.2 — Windows kept getting a login form whose Continue did nothing
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_windows_keeps_the_browsers_native_user_agent(monkeypatch):
    """Edge/Chrome on Windows must not be told it is a Linux browser."""
    monkeypatch.setattr(bl, "_PLATFORM_IS_WINDOWS", True)
    manager, page, _context, browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}

    result = await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert result["step"] == "code"
    assert "user_agent" not in browser.kwargs
    assert browser.kwargs["locale"] == "zh-TW"
    assert browser.kwargs["viewport"] == {"width": 1280, "height": 900}


@pytest.mark.asyncio
async def test_start_hides_webdriver_and_waits_for_hydration():
    manager, page, context, _browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}

    await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert any("webdriver" in script for script in context.init_scripts)
    assert page.goto_kwargs["wait_until"] == "load"
    assert "networkidle" in page.load_states


@pytest.mark.asyncio
async def test_start_refills_when_hydration_clears_the_identifier():
    """React wipes the field right after it was filled: type it again."""
    manager, page, _context, _browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}
    page.clear_once.add(IDENT)

    result = await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert result["step"] == "code"
    attempted = [f for f in page.fills if f[0] == IDENT]
    assert len(attempted) == 2
    assert page.values[(IDENT, None)] == "someone@example.com"


@pytest.mark.asyncio
async def test_start_nudges_continue_when_react_missed_the_first_click():
    manager, page, _context, _browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}
    page.swallow_first.add(CONTINUE)

    result = await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert result["step"] == "code"
    assert page.clicks.count(CONTINUE) >= 2


KINDS = {"error", "page", "auth", "expired", "unavailable", "network"}


def test_every_error_message_fits_two_lines():
    """使用者的要求：紅字要短，明細寫進 data/musehub.log。"""
    source = pathlib.Path(bl.__file__).read_text(encoding="utf-8")
    blocks = re.findall(r"raise BrowserLogin(?:Error|Unavailable)\((.*?)\)",
                        source, re.S)
    assert blocks
    for block in blocks:
        shown = "".join(part for part in re.findall(r'"([^"]*)"', block)
                        if part not in KINDS)
        assert len(shown) <= 45, shown
        assert "\n" not in shown
    assert len(str(BrowserLoginUnavailable())) <= 45


def test_code_selectors_cover_localised_and_fixed_length_fields():
    for selector in ('input[aria-label*="驗證碼"]',
                     'input[aria-label*="安全碼"]',
                     'input[aria-label*="コード"]',
                     'input[placeholder*="驗證碼"]',
                     'input[aria-label*="code" i]',
                     'input[placeholder*="code" i]',
                     'input[maxlength="6"]'):
        assert selector in CODE_SELECTORS


@pytest.mark.asyncio
async def test_first_page_failure_stays_short_and_logs_the_page_text(caplog):
    """The marketing copy the user saw belongs in the log, not the dialog."""
    import logging

    manager, page, context, _browser, _pw = build()
    page.transitions[CONTINUE] = set()
    page.body_text = ("登入 Muse，能為你完成各項任務的 AI Muse "
                      "手機號碼或電子郵件地址 (必填) 繼續")

    with caplog.at_level(logging.WARNING, logger="musehub.browser_login"):
        with pytest.raises(BrowserLoginError) as exc:
            await manager.start(bot_id="bot1", identifier="muse@example.com")

    message = str(exc.value)
    assert exc.value.kind == "page"
    assert "未進入下一步" in message
    assert "手動貼 Cookie" in message
    assert "手機號碼或電子郵件地址" not in message
    assert any("手機號碼或電子郵件地址" in record.getMessage()
               for record in caplog.records)
    assert context.closed is True


@pytest.mark.asyncio
async def test_start_rejects_empty_identifier():
    manager, _page, _context, _browser, _pw = build()
    with pytest.raises(BrowserLoginError) as exc:
        await manager.start(bot_id="bot1", identifier="   ")
    assert "Email" in str(exc.value)


@pytest.mark.asyncio
async def test_start_closes_context_when_login_field_missing():
    manager, page, context, _browser, _pw = build()
    page.body_text = "Checking your browser before accessing"

    async def goto(url, wait_until=None, timeout=None):
        page.url = url
        page.visible = set()

    page.goto = goto

    with pytest.raises(BrowserLoginError) as exc:
        await manager.start(bot_id="bot1", identifier="someone@example.com")
    assert exc.value.kind == "page"
    assert "登入欄位" in str(exc.value)
    assert context.closed is True
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_start_closes_context_when_no_step_appears():
    manager, page, context, _browser, _pw = build()
    page.transitions[CONTINUE] = set()  # nothing appears after Continue

    with pytest.raises(BrowserLoginError) as exc:
        await manager.start(bot_id="bot1", identifier="someone@example.com")
    assert exc.value.kind == "page"
    assert context.closed is True
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_start_reports_network_failure():
    manager, page, context, _browser, _pw = build()
    page.fail_goto = "ERR_NAME_NOT_RESOLVED"

    with pytest.raises(BrowserLoginError) as exc:
        await manager.start(bot_id="bot1", identifier="someone@example.com")
    assert exc.value.kind == "network"
    assert context.closed is True


@pytest.mark.asyncio
async def test_start_without_playwright_is_unavailable():
    manager = BrowserLoginManager(
        playwright_loader=lambda: FakeFactory(error=ImportError("no playwright")),
        timeouts=FAST)
    with pytest.raises(BrowserLoginUnavailable) as exc:
        await manager.start(bot_id="bot1", identifier="someone@example.com")
    assert exc.value.kind == "unavailable"


# --------------------------------------------------------------------------- #
# phase 2: code / password → cookie header
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_verify_with_code_returns_cookie_header():
    manager, page, context, _browser, _pw = build(cookies=COOKIES)
    page.transitions[CONTINUE] = {CODE}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")

    result = await manager.verify(login_session_id=start["login_session_id"], secret=" 123 456 ")

    assert (CODE, None, "123456") in page.fills
    assert result["header"] == "hatch_sess=sess-abc; hatch_gw=gw-1; datr=d-42"
    assert result["identifier"] == "someone@example.com"
    assert "hatch_sess" in result["cookies"]
    assert context.closed is True
    assert manager.active_count() == 0
    assert context.cookie_urls == ["https://muse.ai/"]


@pytest.mark.asyncio
async def test_verify_with_password_returns_cookie_header():
    manager, page, context, _browser, _pw = build(cookies=COOKIES)
    page.transitions[CONTINUE] = {PASSWORD}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")

    result = await manager.verify(login_session_id=start["login_session_id"], secret="pa55word")

    assert (PASSWORD, None, "pa55word") in page.fills
    assert "hatch_sess=sess-abc" in result["header"]
    assert context.closed is True


@pytest.mark.asyncio
async def test_verify_wrong_code_keeps_session_for_retry():
    manager, page, context, _browser, _pw = build(cookies=[])
    page.transitions[CONTINUE] = {CODE}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")

    with pytest.raises(BrowserLoginError) as exc:
        await manager.verify(login_session_id=start["login_session_id"], secret="000000")
    assert exc.value.kind == "auth"
    assert manager.active_count() == 1
    assert context.closed is False

    # the session is still usable: now the browser has the cookie
    context.cookies_value = COOKIES
    result = await manager.verify(login_session_id=start["login_session_id"], secret="123456")
    assert "hatch_sess" in result["header"]
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_verify_rejects_non_numeric_code_without_touching_page():
    manager, page, _context, _browser, _pw = build(cookies=COOKIES)
    page.transitions[CONTINUE] = {CODE}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")
    before = list(page.fills)

    with pytest.raises(BrowserLoginError) as exc:
        await manager.verify(login_session_id=start["login_session_id"], secret="abcdef")
    assert "6 碼數字" in str(exc.value)
    assert page.fills == before


@pytest.mark.asyncio
async def test_verify_unknown_session_expires():
    manager, _page, _context, _browser, _pw = build(cookies=COOKIES)
    with pytest.raises(BrowserLoginError) as exc:
        await manager.verify(login_session_id="nope", secret="123456")
    assert exc.value.kind == "expired"


@pytest.mark.asyncio
async def test_verify_fills_split_digit_boxes():
    manager, page, context, _browser, _pw = build(cookies=COOKIES)
    # Six 1-char boxes appear instead of one code input.
    page.boxes_after[CONTINUE] = 6

    start = await manager.start(bot_id="bot1", identifier="someone@example.com")
    assert start["step"] == "code"
    result = await manager.verify(login_session_id=start["login_session_id"], secret="123456")
    assert "hatch_sess=sess-abc" in result["header"]
    assert [f[2] for f in page.fills if f[1] is not None] == list("123456")
    assert context.closed is True


# --------------------------------------------------------------------------- #
# cancel / TTL / shutdown
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_cancel_closes_context():
    manager, page, context, _browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")

    assert await manager.cancel(start["login_session_id"]) == 1
    assert context.closed is True
    assert manager.active_count() == 0
    assert await manager.cancel(start["login_session_id"]) == 0


@pytest.mark.asyncio
async def test_cancel_by_bot_closes_all_its_sessions():
    page = FakePage()
    page.transitions[CONTINUE] = {CODE}
    manager, page, context, _browser, _pw = build(page=page)

    first = await manager.start(bot_id="bot1", identifier="a@example.com")
    # a second context is needed for a second attempt of the same bot
    second_page = FakePage()
    second_page.transitions[CONTINUE] = {CODE}
    second_context = FakeContext(second_page, [])
    manager._browser.context = second_context
    second = await manager.start(bot_id="bot1", identifier="b@example.com")

    assert await manager.cancel(bot_id="bot1") == 2
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_sweep_closes_idle_sessions():
    manager, page, context, _browser, _pw = build()
    page.transitions[CONTINUE] = {CODE}
    start = await manager.start(bot_id="bot1", identifier="someone@example.com")

    manager._sessions[start["login_session_id"]].touched_at -= 61
    assert await manager.sweep() == 1
    assert context.closed is True
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_aclose_closes_everything():
    manager, page, context, browser, pw = build()
    page.transitions[CONTINUE] = {CODE}
    await manager.start(bot_id="bot1", identifier="someone@example.com")

    await manager.aclose()
    assert context.closed is True
    assert browser.closed is True
    assert pw.stopped is True
    assert manager.active_count() == 0


@pytest.mark.asyncio
async def test_max_sessions_evicts_oldest():
    page = FakePage()
    page.transitions[CONTINUE] = {CODE}
    manager, page, context, _browser, _pw = build(page=page)
    manager.max_sessions = 1
    await manager.start(bot_id="bot1", identifier="a@example.com")

    other_page = FakePage()
    other_page.transitions[CONTINUE] = {CODE}
    manager._browser.context = FakeContext(other_page, [])
    await manager.start(bot_id="bot2", identifier="b@example.com")

    assert manager.active_count() == 1
    assert context.closed is True


# --------------------------------------------------------------------------- #
# regression (2026-12-11): the default loader must hand back a startable factory
#
# The shipped 1.2.0 build returned the bare ``async_playwright`` function, so
# ``_ensure_browser()`` called ``factory.start()`` on a function and every
# automatic login answered 503. These two tests drive the real default loader
# against a fake ``playwright.async_api`` module, so the wiring itself is
# covered even though no browser is installed on the test machine.
# --------------------------------------------------------------------------- #

class FakePlaywrightModule:
    def __init__(self, playwright):
        self.playwright = playwright
        self.calls = 0

    def async_playwright(self):
        self.calls += 1
        return FakeFactory(self.playwright)


def _install_fake_playwright(monkeypatch, playwright):
    import sys
    import types

    module = types.ModuleType("playwright.async_api")
    holder = FakePlaywrightModule(playwright)
    module.async_playwright = holder.async_playwright
    package = types.ModuleType("playwright")
    package.async_api = module
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", module)
    return holder


def test_default_loader_returns_context_manager_not_bare_function(monkeypatch):
    browser = FakeBrowser(FakeContext(FakePage()))
    pw = FakePlaywright(browser)
    holder = _install_fake_playwright(monkeypatch, pw)

    factory = _default_loader()

    assert factory is not holder.async_playwright, "loader must call async_playwright()"
    assert holder.calls == 1
    assert asyncio.run(factory.start()) is pw


@pytest.mark.asyncio
async def test_manager_with_default_loader_launches_and_closes_chromium(monkeypatch):
    context = FakeContext(FakePage())
    browser = FakeBrowser(context)
    pw = FakePlaywright(browser)
    _install_fake_playwright(monkeypatch, pw)

    manager = BrowserLoginManager(timeouts=dict(FAST))
    try:
        assert await manager._ensure_browser() is browser
    finally:
        await manager.aclose()

    assert pw.launch_kwargs["headless"] is True
    assert "--no-sandbox" in pw.launch_kwargs["args"]
    assert browser.closed is True
    assert pw.stopped is True


@pytest.mark.asyncio
async def test_manager_with_default_loader_reports_unavailable_without_playwright(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    manager = BrowserLoginManager(timeouts=dict(FAST))
    with pytest.raises(BrowserLoginUnavailable):
        await manager._ensure_browser()
