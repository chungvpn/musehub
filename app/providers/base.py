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
    # Files the user attached to this turn. ``path`` is an absolute local path
    # the provider may read; the other keys match the public API shape.
    attachments: list[dict] = field(default_factory=list)
    # Providers call this with new bytes (a generated image, a file the agent
    # produced) so the hub can store it and push it to the open messages.
    add_attachment: Callable[..., Awaitable[dict | None]] | None = None

    def cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())

    async def emit_attachment(self, data: bytes, filename: str, mime: str = "",
                              kind: str | None = None) -> dict | None:
        if not self.add_attachment or not data:
            return None
        try:
            return await self.add_attachment(data=data, filename=filename,
                                             mime=mime, kind=kind)
        except Exception:
            return None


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
