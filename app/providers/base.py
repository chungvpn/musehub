"""Provider abstraction: every bot is either a muse.ai account, an
OpenAI-compatible endpoint, Gemini, or the built-in demo echo."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable


class ProviderError(RuntimeError):
    """A failure that should be shown to the user in the chat."""

    def __init__(self, message: str, kind: str = "provider"):
        super().__init__(message)
        self.kind = kind


@dataclass
class ReplyContext:
    bot: dict
    room: dict
    user_name: str
    system_prompt: str
    transcript: str
    messages: list[dict] = field(default_factory=list)
    session_id: str | None = None
    save_session: Callable[[str], Awaitable[None]] | None = None
    cancel_check: Callable[[], bool] | None = None
    on_status: Callable[[str, str], Awaitable[None]] | None = None

    def cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())


class BaseProvider:
    kind = "base"

    def __init__(self, bot: dict, settings):
        self.bot = bot
        self.settings = settings

    async def test(self) -> dict:
        raise NotImplementedError

    def stream(self, ctx: ReplyContext) -> AsyncIterator[str]:  # pragma: no cover
        raise NotImplementedError

    async def aclose(self) -> None:
        return None
