"""Headless Chromium login for muse.ai — email code or password → cookie header.

muse.ai has no "email + API" login, and ``hatch_sess`` is ``HttpOnly`` so it
cannot be read from JavaScript. The way to get a cookie without hand-copying
DevTools is to drive the real login page in a browser. This module does that
inside the MuseHub server:

* every attempt gets its own Playwright ``browser.new_context()`` — a fully
  isolated cookie jar, the same idea as a separate Chrome profile, so ten Muse
  accounts can be signed in one after another without ever sharing state;
* the flow is the real one on ``https://muse.ai/``::

      input[placeholder*="Mobile number or email" i]
        → button:has-text("Continue")
        → 6-digit code  input[inputmode="numeric"] / input[name="code"]
          or password   input[type="password"]

* a half-finished attempt is kept alive for ``ttl_seconds`` of inactivity
  (default 5 minutes) so the person can read the mail and type the code, then
  it is closed automatically. Every context is closed on cancel, success,
  timeout and server shutdown.

Playwright itself is imported lazily: MuseHub still starts, and its test suite
still runs, on a machine without Chromium. Only the login endpoints then report
that automatic login is unavailable (HTTP 503).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from .cookies import CookieParseError, parse_cookies

log = logging.getLogger("musehub.browser_login")

LOGIN_URL = "https://muse.ai/"

# The identifier field on the landing page. muse.ai localises its labels, so
# the attribute-based selectors (autocomplete / inputmode) matter most; the
# English and Traditional Chinese placeholders keep the intent readable.
IDENTIFIER_SELECTORS: tuple[str, ...] = (
    'input[placeholder*="Mobile number or email" i]',
    'input[aria-label*="Mobile number or email" i]',
    'input[placeholder*="手機號碼或電子郵件"]',
    'input[aria-label*="手機號碼或電子郵件"]',
    'input[placeholder*="電子郵件"]',
    'input[placeholder*="Email" i]',
    'input[autocomplete="username webauthn"]',
    'input[autocomplete="username"]',
    'input[inputmode="email"]',
    'input[type="email"]',
    '[data-testid="native-auth-access-pane"] input[type="text"]',
)

CONTINUE_SELECTORS: tuple[str, ...] = (
    'button:has-text("Continue")',
    'button:has-text("繼續")',
    'button:has-text("Next")',
    'button:has-text("下一步")',
    'button[type="submit"]',
)

CODE_SELECTORS: tuple[str, ...] = (
    'input[inputmode="numeric"]',
    'input[name="code"]',
    'input[autocomplete="one-time-code"]',
    'input[type="text"][maxlength="6"]',
    'input[aria-label*="digit" i]',
)

# Six 1-character boxes are a common variant; matched separately because the
# code has to be spread across them rather than typed into one field.
BOX_SELECTOR = 'input[inputmode="numeric"], input[aria-label*="digit" i]'

PASSWORD_SELECTORS: tuple[str, ...] = ('input[type="password"]',)

# Some accounts first land on a "choose how to verify" pane.
CODE_CHOICE_SELECTORS: tuple[str, ...] = (
    'button:has-text("Use a code")',
    'button:has-text("verification code")',
    'button:has-text("Email me a code")',
    'button:has-text("Send code")',
    'button:has-text("傳送驗證碼")',
    'button:has-text("使用驗證碼")',
    'button:has-text("寄送驗證碼")',
    'a:has-text("Use a code")',
    'a:has-text("使用驗證碼")',
)

SUBMIT_SELECTORS: tuple[str, ...] = (
    'button:has-text("Continue")',
    'button:has-text("繼續")',
    'button:has-text("Verify")',
    'button:has-text("驗證")',
    'button:has-text("Log in")',
    'button:has-text("Sign in")',
    'button:has-text("Submit")',
    'button[type="submit"]',
    'button:has-text("登入")',
)

LAUNCH_ARGS: tuple[str, ...] = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
)

# Browsers to try, in order. ``None`` means Playwright's own Chromium (what a
# Linux container installs with ``playwright install chromium``); the channels
# use a browser that is already installed on the machine — every Windows 10/11
# has Microsoft Edge, many have Chrome — so a single-file MuseHub.exe does not
# have to carry the ~200 MB Chromium download.
CHANNEL_CANDIDATES: tuple[str | None, ...] = (None, "msedge", "chrome")

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

CODE_RE = re.compile(r"^\d{4,8}$")

# Timeouts in one place so tests can shrink them to milliseconds.
DEFAULT_TIMEOUTS: dict[str, float] = {
    "page_load_ms": 45000,
    "identifier_ms": 25000,
    "continue_click_ms": 10000,
    "step_ms": 30000,
    "code_choice_ms": 3000,
    "code_choice_step_ms": 15000,
    "submit_click_ms": 4000,
    "cookie_wait_s": 75.0,
    "poll_ms": 250,
}


class BrowserLoginError(RuntimeError):
    """A login attempt failed; the message is user-facing Traditional Chinese."""

    def __init__(self, message: str, kind: str = "error") -> None:
        super().__init__(message)
        self.kind = kind


class BrowserLoginUnavailable(BrowserLoginError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message or "伺服器沒有安裝無頭瀏覽器（Playwright Chromium），自動登入暫時無法使用；"
            "請改用下方手動貼 Cookie。",
            kind="unavailable")


def _default_loader() -> Any:
    """Return the ``async_playwright()`` context manager, or raise BrowserLoginUnavailable."""
    try:
        from playwright.async_api import async_playwright  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on the host image
        raise BrowserLoginUnavailable(
            "伺服器沒有安裝無頭瀏覽器（Playwright Chromium），自動登入暫時無法使用；"
            "請改用下方手動貼 Cookie。") from exc
    return async_playwright()


def _short(exc: BaseException, limit: int = 180) -> str:
    text = " ".join(str(exc).split())
    return text[:limit]


# --------------------------------------------------------------------------- #
# small page helpers — kept on the locator API so they are easy to fake in tests
# --------------------------------------------------------------------------- #

async def _wait_visible(page: Any, selectors: Sequence[str], timeout_ms: int,
                        poll_ms: int = 250) -> str | None:
    """Return the first selector that is visible before the deadline."""
    deadline = time.monotonic() + max(0, timeout_ms) / 1000
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    return sel
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll_ms / 1000)


async def _click_any(page: Any, selectors: Sequence[str], timeout_ms: int) -> bool:
    sel = await _wait_visible(page, selectors, timeout_ms)
    if not sel:
        return False
    try:
        await page.locator(sel).first.click(timeout=10000)
    except Exception:
        return False
    return True


async def _fill_any(page: Any, selector: str, value: str) -> bool:
    try:
        loc = page.locator(selector).first
        await loc.click(timeout=8000)
        await loc.fill(value)
    except Exception:
        return False
    return True


async def _detect_step(page: Any, timeout_ms: int) -> str | None:
    sel = await _wait_visible(page, CODE_SELECTORS + PASSWORD_SELECTORS, timeout_ms)
    if sel is None:
        return None
    return "password" if sel in PASSWORD_SELECTORS else "code"


async def _fill_code(page: Any, code: str) -> bool:
    """Type the code into a single field, or spread it over split digit boxes."""
    try:
        boxes = page.locator(BOX_SELECTOR)
        if await boxes.count() >= max(2, len(code)):
            for i, ch in enumerate(code):
                await boxes.nth(i).fill(ch)
            return True
    except Exception:
        pass
    for sel in CODE_SELECTORS:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await loc.click(timeout=8000)
                await loc.fill(code)
                return True
        except Exception:
            continue
    return False


async def _page_hint(page: Any) -> str:
    """Last visible words on the page, used to explain an unexpected state."""
    try:
        text = await page.locator("body").inner_text(timeout=2500)
    except Exception:
        return ""
    text = " ".join(str(text).split())
    return text[:220]


def cookie_header_from(cookies: Iterable[dict]) -> str:
    """``name=value; …`` for every muse.ai cookie in a Playwright cookie list."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cookie in cookies:
        name = str(cookie.get("name") or "").strip()
        value = str(cookie.get("value") or "")
        domain = str(cookie.get("domain") or "").lower().lstrip(".")
        if not name or name in seen:
            continue
        if not (domain == "muse.ai" or domain.endswith(".muse.ai")):
            continue
        seen.add(name)
        pairs.append((name, value))
    return "; ".join(f"{name}={value}" for name, value in pairs)


def _has_session_cookie(header: str) -> bool:
    return any(part.split("=", 1)[0] == "hatch_sess"
               for part in header.split("; ") if "=" in part)


async def _safe_close(obj: Any) -> None:
    if obj is None:
        return
    try:
        await obj.close()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# session bookkeeping
# --------------------------------------------------------------------------- #

@dataclass
class LoginSession:
    id: str
    bot_id: str
    identifier: str
    step: str
    context: Any
    page: Any
    created_at: float = field(default_factory=time.monotonic)
    touched_at: float = field(default_factory=time.monotonic)


class BrowserLoginManager:
    """Owns the shared Chromium instance and one isolated context per attempt."""

    def __init__(self, *, ttl_seconds: float = 300.0, headless: bool = True,
                 max_sessions: int = 12,
                 playwright_loader: Callable[[], Any] | None = None,
                 timeouts: dict[str, float] | None = None) -> None:
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self.headless = headless
        self.max_sessions = max(1, int(max_sessions))
        self._loader = playwright_loader or _default_loader
        self._t = dict(DEFAULT_TIMEOUTS)
        if timeouts:
            self._t.update({k: v for k, v in timeouts.items() if k in self._t})
        self._pw: Any = None
        self._browser: Any = None
        # Which browser actually served the login: "chromium", "msedge" or "chrome".
        self.channel: str = ""
        self._launch_lock = asyncio.Lock()
        self._sessions: dict[str, LoginSession] = {}
        self._sweeper: asyncio.Task | None = None

    # -- lifecycle ---------------------------------------------------------
    async def _ensure_browser(self) -> Any:
        async with self._launch_lock:
            browser = self._browser
            if browser is not None:
                connected = getattr(browser, "is_connected", None)
                try:
                    alive = bool(connected()) if callable(connected) else True
                except Exception:
                    alive = False
                if alive:
                    return browser
                self._browser = None
            if self._pw is None:
                try:
                    factory = self._loader()
                    self._pw = await factory.start()
                except BrowserLoginError:
                    raise
                except Exception as exc:
                    log.exception("playwright start failed")
                    raise BrowserLoginUnavailable() from exc
            try:
                self._browser = await self._launch_browser(self._pw)
            except BrowserLoginError:
                raise
            except Exception as exc:
                raise BrowserLoginError(
                    f"無法啟動無頭瀏覽器：{exc}。請確認容器已安裝 Chromium。",
                    kind="unavailable") from exc
            return self._browser

    async def _launch_browser(self, pw: Any) -> Any:
        """Launch the first browser that works: Chromium → Edge → Chrome.

        Playwright reports a missing browser as a ``launch`` failure, so the
        fallback chain is simply retried with ``channel`` set. On a Windows
        machine without the Playwright Chromium download this lands on the
        built-in Edge and automatic cookie capture keeps working.
        """
        failures: list[str] = []
        for channel in CHANNEL_CANDIDATES:
            kwargs: dict[str, Any] = {"headless": self.headless, "args": list(LAUNCH_ARGS)}
            if channel:
                kwargs["channel"] = channel
            try:
                browser = await pw.chromium.launch(**kwargs)
            except Exception as exc:  # missing browser, blocked launch, …
                failures.append(f"{channel or 'chromium'}: {_short(exc, 90)}")
                continue
            self.channel = channel or "chromium"
            if channel:
                log.info("muse login uses the installed %s browser", channel)
            return browser
        raise BrowserLoginUnavailable(
            "找不到可用的瀏覽器（" + "；".join(failures) + "）。MuseHub.exe 不內建 Chromium，"
            "自動登入需要這台電腦已安裝 Microsoft Edge 或 Google Chrome"
            "（Windows 10／11 一定有 Edge）；也可以改用手動貼 Cookie。")

    def start_sweeper(self, interval: float = 30.0) -> None:
        if self._sweeper and not self._sweeper.done():
            return
        self._sweeper = asyncio.create_task(self._sweep_loop(interval))

    async def _sweep_loop(self, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.sweep()
                except Exception:  # never let the sweeper die
                    log.exception("muse login sweeper failed")
        except asyncio.CancelledError:
            return

    async def sweep(self) -> int:
        """Close contexts idle longer than the TTL. Returns how many closed."""
        now = time.monotonic()
        stale = [sid for sid, s in self._sessions.items()
                 if now - s.touched_at > self.ttl_seconds]
        for sid in stale:
            await self._drop(sid)
        return len(stale)

    async def aclose(self) -> None:
        if self._sweeper:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except (asyncio.CancelledError, Exception):
                pass
            self._sweeper = None
        for sid in list(self._sessions):
            await self._drop(sid)
        await _safe_close(self._browser)
        self._browser = None
        pw, self._pw = self._pw, None
        self.channel = ""
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass

    def active_count(self) -> int:
        return len(self._sessions)

    async def _drop(self, session_id: str) -> bool:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        await _safe_close(session.context)
        return True

    async def _register(self, session: LoginSession) -> None:
        while len(self._sessions) >= self.max_sessions:
            oldest = min(self._sessions.values(), key=lambda s: s.touched_at)
            await self._drop(oldest.id)
        self._sessions[session.id] = session

    def _take(self, session_id: str) -> LoginSession | None:
        session = self._sessions.get(session_id)
        if session is None:
            return None
        session.touched_at = time.monotonic()
        return session

    # -- phase 1: identifier → code / password -----------------------------
    async def start(self, *, bot_id: str, identifier: str) -> dict:
        identifier = (identifier or "").strip()
        if not identifier:
            raise BrowserLoginError("請輸入 Muse 帳號的 Email 或手機號碼。")
        if len(identifier) > 160 or any(ch in identifier for ch in "\r\n"):
            raise BrowserLoginError("Email／手機號碼格式不正確。")

        browser = await self._ensure_browser()
        try:
            context = await browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=USER_AGENT, locale="zh-TW")
        except Exception as exc:
            raise BrowserLoginError(f"無法建立隔離瀏覽環境：{exc}", kind="unavailable") from exc

        try:
            page = await context.new_page()
        except Exception as exc:
            await _safe_close(context)
            raise BrowserLoginError(f"無法開啟登入頁：{exc}", kind="unavailable") from exc

        try:
            try:
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                raise BrowserLoginError(
                    f"連不上 muse.ai（{type(exc).__name__}）。請確認伺服器對外網路正常。",
                    kind="network") from exc

            field_sel = await _wait_visible(page, IDENTIFIER_SELECTORS,
                                            int(self._t["identifier_ms"]),
                                            poll_ms=self._t["poll_ms"])
            if not field_sel:
                hint = await _page_hint(page)
                raise BrowserLoginError(
                    "muse.ai 沒有出現登入信箱欄位（可能被防機器人驗證攔住或有新版頁面）。"
                    + (f" 頁面顯示：{hint}" if hint else "")
                    + " 請稍後再試，或改用手動貼 Cookie。", kind="page")
            if not await _fill_any(page, field_sel, identifier):
                raise BrowserLoginError("無法在 muse.ai 的登入欄位輸入 Email，請再試一次。",
                                        kind="page")
            if not await _click_any(page, CONTINUE_SELECTORS,
                                    int(self._t["continue_click_ms"])):
                # Enter usually submits the form if the button moved.
                try:
                    await page.locator(field_sel).first.press("Enter")
                except Exception:
                    raise BrowserLoginError(
                        "找不到「Continue」按鈕，muse.ai 頁面可能改版了。", kind="page")
            step = await _detect_step(page, int(self._t["step_ms"]))
            if step is None:
                # Some accounts first ask how to verify.
                if await _click_any(page, CODE_CHOICE_SELECTORS, int(self._t["code_choice_ms"])):
                    step = await _detect_step(page, int(self._t["code_choice_step_ms"]))
            if step is None:
                hint = await _page_hint(page)
                raise BrowserLoginError(
                    "送出後沒有看到驗證碼或密碼欄位。"
                    + (f" 頁面顯示：{hint}" if hint else "")
                    + " 請確認 Email 是否正確，或改用手動貼 Cookie。", kind="page")

            session = LoginSession(id=uuid.uuid4().hex, bot_id=bot_id,
                                   identifier=identifier, step=step,
                                   context=context, page=page)
            await self._register(session)
            log.info("muse login started bot=%s step=%s", bot_id, step)
            message = ("已寄出驗證碼，請到信箱（含垃圾郵件）找出 6 碼數字後填入。"
                       if step == "code" else "此帳號有設定密碼，請輸入 Muse 密碼完成登入。")
            return {"login_session_id": session.id, "step": step, "message": message}
        except BrowserLoginError:
            await _safe_close(context)
            raise
        except Exception as exc:
            await _safe_close(context)
            raise BrowserLoginError(f"登入流程失敗：{exc}", kind="error") from exc

    # -- phase 2: code / password → cookies --------------------------------
    async def verify(self, *, login_session_id: str, secret: str) -> dict:
        session = self._take(login_session_id)
        if session is None:
            raise BrowserLoginError(
                "這個登入流程已逾時或不存在（閒置超過 5 分鐘會自動關閉），請重新開始。",
                kind="expired")
        secret = (secret or "").strip()
        if not secret:
            raise BrowserLoginError("請輸入驗證碼或密碼。")
        if session.step == "code":
            digits = re.sub(r"\s+", "", secret)
            if not CODE_RE.match(digits):
                raise BrowserLoginError("驗證碼應為 6 碼數字，請確認後再輸入。")
            secret = digits
        if len(secret) > 200:
            raise BrowserLoginError("輸入內容過長，請確認是驗證碼或密碼。")

        page, context = session.page, session.context
        try:
            if session.step == "code":
                filled = await _fill_code(page, secret)
                if not filled:
                    raise BrowserLoginError(
                        "找不到驗證碼輸入框，請按「取消」後重新開始登入。", kind="page")
            else:
                if not await _fill_any(page, PASSWORD_SELECTORS[0], secret):
                    raise BrowserLoginError(
                        "找不到密碼輸入框，請按「取消」後重新開始登入。", kind="page")
            # Many of these forms auto-submit; clicking is best effort.
            await _click_any(page, SUBMIT_SELECTORS, int(self._t["submit_click_ms"]))

            cookies, header = await self._wait_for_cookies(
                context, deadline_s=float(self._t["cookie_wait_s"]))
            if not header:
                hint = await _page_hint(page)
                raise BrowserLoginError(
                    "登入沒有完成：muse.ai 沒有給出 hatch_sess。"
                    + (" 驗證碼或密碼可能不正確。" if session.step == "code" else " 密碼可能不正確。")
                    + (f" 頁面顯示：{hint}" if hint else "")
                    + " 可以再試一次，或按「取消」重新開始。", kind="auth")
            try:
                header = parse_cookies(header)
            except CookieParseError as exc:
                raise BrowserLoginError(f"取得的 Cookie 無法使用：{exc}", kind="auth") from exc

            names = [part.split("=", 1)[0] for part in header.split("; ") if "=" in part]
            await _safe_close(context)
            self._sessions.pop(login_session_id, None)
            log.info("muse login finished bot=%s cookies=%d", session.bot_id, len(names))
            return {
                "header": header,
                "bot_id": session.bot_id,
                "cookies": names,
                "cookie_details": [{"name": c.get("name"), "domain": c.get("domain")}
                                   for c in cookies if str(c.get("name") or "") in names],
            }
        except BrowserLoginError:
            # Keep the context open so a wrong code can be retyped within the TTL.
            if login_session_id not in self._sessions:
                await _safe_close(context)
            raise
        except Exception as exc:
            await _safe_close(context)
            self._sessions.pop(login_session_id, None)
            raise BrowserLoginError(f"登入流程失敗：{exc}") from exc

    async def _wait_for_cookies(self, context: Any,
                                deadline_s: float) -> tuple[list[dict], str]:
        deadline = time.monotonic() + deadline_s
        last: list[dict] = []
        while True:
            try:
                cookies = await context.cookies(["https://muse.ai/"])
            except TypeError:  # very old Playwright signature
                cookies = await context.cookies()
            except Exception:
                cookies = []
            if cookies:
                last = cookies
                header = cookie_header_from(cookies)
                if _has_session_cookie(header):
                    return cookies, header
            if time.monotonic() >= deadline:
                return last, ""
            await asyncio.sleep(min(0.5, max(0.02, deadline_s / 20)))

    # -- phase 3: cancel ---------------------------------------------------
    async def cancel(self, login_session_id: str | None = None,
                     *, bot_id: str | None = None) -> int:
        """Close one attempt, or every attempt of a bot when no id is given."""
        targets: list[str]
        if login_session_id:
            targets = [login_session_id] if login_session_id in self._sessions else []
        elif bot_id:
            targets = [sid for sid, s in self._sessions.items() if s.bot_id == bot_id]
        else:
            targets = []
        closed = 0
        for sid in targets:
            if await self._drop(sid):
                closed += 1
        return closed
