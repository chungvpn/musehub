"""Provider registry: builds and caches one provider object per bot, keyed by
the configuration that the provider depends on."""

from __future__ import annotations

import threading

from .base import BaseProvider, ProviderError, ReplyContext
from .demo import DemoProvider
from .gemini import GeminiProvider
from .muse_provider import MuseProvider
from .openai_compat import OpenAICompatProvider

KINDS = {
    "muse": ("muse.ai（Cookie）", MuseProvider),
    "openai": ("OpenAI 相容 API", OpenAICompatProvider),
    "gemini": ("Google Gemini API", GeminiProvider),
    "demo": ("測試用回聲", DemoProvider),
}


class ProviderRegistry:
    def __init__(self, settings):
        self.settings = settings
        self._cache: dict[str, tuple[tuple, BaseProvider]] = {}
        self._lock = threading.Lock()

    def get(self, bot: dict) -> BaseProvider:
        cls = KINDS.get(bot.get("kind"), (None, None))[1]
        if cls is None:
            raise ProviderError(f"不支援的機器人類型：{bot.get('kind')}")
        signature = (bot.get("kind"), bot.get("secret"), bot.get("base_url"),
                     bot.get("model"), bot.get("muse_session_mode"), bot.get("vm_id"))
        with self._lock:
            cached = self._cache.get(bot["id"])
            if cached and cached[0] == signature:
                return cached[1]
        provider = cls(bot, self.settings)
        with self._lock:
            old = self._cache.get(bot["id"])
            self._cache[bot["id"]] = (signature, provider)
        if old:
            try:
                import asyncio
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    loop.create_task(old[1].aclose())
            except Exception:
                pass
        return provider

    async def drop(self, bot_id: str) -> None:
        with self._lock:
            cached = self._cache.pop(bot_id, None)
        if cached:
            await cached[1].aclose()

    async def close_all(self) -> None:
        with self._lock:
            items = list(self._cache.values())
            self._cache.clear()
        for _sig, provider in items:
            await provider.aclose()
