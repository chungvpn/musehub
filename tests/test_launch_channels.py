"""Browser fallback chain: Playwright Chromium → installed Edge → Chrome.

``MuseHub.exe`` cannot carry Playwright's ~200 MB Chromium download, so on
Windows the manager has to drive the browser that is already there (Edge ships
with Windows 10/11). These tests use a fake ``chromium.launch`` that refuses
channels the way Playwright does when the executable is absent.
"""

import pytest

from app.muse.browser_login import BrowserLoginManager, BrowserLoginUnavailable

FAST = {"page_load_ms": 300, "identifier_ms": 40, "step_ms": 40,
        "cookie_wait_s": 0.05, "poll_ms": 10}


class FakeBrowser:
    def __init__(self, channel=""):
        self.channel = channel
        self.closed = False

    async def new_context(self, **_kwargs):
        raise AssertionError("context creation not needed for launch tests")

    def is_connected(self):
        return True

    async def close(self):
        self.closed = True


class RecordingChromium:
    """Fails for every channel listed in ``missing``, like a missing browser."""

    def __init__(self, missing=(), launch_error=None):
        self.missing = set(missing)
        self.launch_error = launch_error
        self.calls = []

    async def launch(self, **kwargs):
        channel = kwargs.get("channel") or "chromium"
        self.calls.append((channel, kwargs))
        if self.launch_error:
            raise self.launch_error
        if channel in self.missing:
            raise RuntimeError(f"Executable doesn't exist for {channel}")
        return FakeBrowser(channel)


class FakePlaywright:
    def __init__(self, chromium):
        self.chromium = chromium
        self.stopped = False

    async def stop(self):
        self.stopped = True


class FakeFactory:
    def __init__(self, playwright):
        self.playwright = playwright

    async def start(self):
        return self.playwright


def manager_for(chromium) -> BrowserLoginManager:
    playwright = FakePlaywright(chromium)
    return BrowserLoginManager(playwright_loader=lambda: FakeFactory(playwright),
                               timeouts=dict(FAST))


@pytest.mark.asyncio
async def test_prefers_playwright_chromium_when_it_exists():
    chromium = RecordingChromium()
    manager = manager_for(chromium)

    await manager._ensure_browser()

    assert [call[0] for call in chromium.calls] == ["chromium"]
    assert manager.channel == "chromium"
    await manager.aclose()


@pytest.mark.asyncio
async def test_falls_back_to_installed_edge():
    chromium = RecordingChromium(missing={"chromium"})
    manager = manager_for(chromium)

    await manager._ensure_browser()

    assert [call[0] for call in chromium.calls] == ["chromium", "msedge"]
    assert chromium.calls[-1][1]["channel"] == "msedge"
    assert manager.channel == "msedge"
    # the hardening flags are kept on every attempt
    assert "--no-sandbox" in chromium.calls[-1][1]["args"]
    await manager.aclose()


@pytest.mark.asyncio
async def test_falls_back_to_chrome_when_chromium_and_edge_are_missing():
    chromium = RecordingChromium(missing={"chromium", "msedge"})
    manager = manager_for(chromium)

    await manager._ensure_browser()

    assert [call[0] for call in chromium.calls] == ["chromium", "msedge", "chrome"]
    assert manager.channel == "chrome"


@pytest.mark.asyncio
async def test_all_browsers_missing_is_a_short_traditional_chinese_error(caplog):
    import logging

    manager = manager_for(RecordingChromium(missing={"chromium", "msedge", "chrome"}))

    with caplog.at_level(logging.WARNING, logger="musehub.browser_login"):
        with pytest.raises(BrowserLoginUnavailable) as exc:
            await manager._ensure_browser()

    message = str(exc.value)
    assert exc.value.kind == "unavailable"
    assert "找不到可用的瀏覽器" in message
    assert "Edge" in message
    assert "手動貼 Cookie" in message
    # Two lines at most: the executable paths belong in the log.
    assert len(message) <= 45
    assert "Executable doesn't exist" not in message
    assert any("Executable doesn't exist" in record.getMessage()
               for record in caplog.records)
