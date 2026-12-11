"""Demo echo bot: lets the user try the UI before any Cookie/API key is set,
and gives the end-to-end test a provider that needs no network."""

from __future__ import annotations

import asyncio
import re

from .base import BaseProvider, ReplyContext


class DemoProvider(BaseProvider):
    kind = "demo"

    async def test(self) -> dict:
        return {"ok": True, "detail": "測試用回聲機器人，不需要任何設定。", "info": {}}

    async def stream(self, ctx: ReplyContext):
        last = ""
        for m in reversed(ctx.messages):
            if m["role"] == "user":
                last = m["content"]
                break
        last = re.sub(r"^\[[^\]]{0,40}\]:\s*", "", last.strip())
        name = ctx.bot.get("name") or "測試機器人"
        reply = (f"（測試回聲）我是 {name}，收到你的訊息：\n{last.strip()[:400]}\n\n"
                 "把這個機器人換成 Muse 帳號或 API，就能真的對話了。")
        for piece in _chunks(reply):
            if ctx.cancelled():
                return
            yield piece
            await asyncio.sleep(0.02)


def _chunks(text: str, size: int = 12):
    for i in range(0, len(text), size):
        yield text[i:i + size]
