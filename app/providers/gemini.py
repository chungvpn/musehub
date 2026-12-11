"""Google Gemini provider (Generatieve Language API, streaming SSE)."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx

from .base import BaseProvider, ProviderError, ReplyContext
from .textutil import error_message_from_body, friendly_http_error

DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-2.5-flash"
MAX_INLINE_BYTES = 15 * 1024 * 1024
TEXT_MIMES = ("text/", "application/json", "text/markdown")


def _base(base_url: str) -> str:
    return (base_url or DEFAULT_BASE).strip().rstrip("/")


def _attachment_parts(attachments: list[dict]) -> list[dict]:
    parts: list[dict] = []
    for att in attachments or []:
        path = att.get("path")
        if not path:
            continue
        try:
            data = Path(path).read_bytes()
        except OSError:
            continue
        mime = att.get("mime") or "application/octet-stream"
        name = att.get("name") or "附件"
        if len(data) > MAX_INLINE_BYTES:
            parts.append({"text": f"（附件 {name} 太大，未內嵌）"})
        elif att.get("kind") == "image" or mime == "application/pdf":
            parts.append({"inline_data": {"mime_type": mime,
                                          "data": base64.b64encode(data).decode("ascii")}})
        elif mime.startswith(TEXT_MIMES):
            text = data.decode("utf-8", "replace")[:12000]
            parts.append({"text": f"[附件 {name}]\n{text}"})
        else:
            parts.append({"text": f"（附件 {name}，{mime}，未內嵌）"})
    return parts


def _contents(messages: list[dict], attachments: list[dict] | None = None) -> list[dict]:
    out = []
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"),
                    default=-1)
    for i, m in enumerate(messages):
        role = "model" if m["role"] == "assistant" else "user"
        parts: list[dict] = [{"text": m["content"]}] if m["content"] else []
        if i == last_user and attachments:
            parts.extend(_attachment_parts(attachments))
        out.append({"role": role, "parts": parts or [{"text": ""}]})
    return out


class GeminiProvider(BaseProvider):
    kind = "gemini"

    def __init__(self, bot: dict, settings):
        super().__init__(bot, settings)
        self.api_key = bot.get("secret") or ""
        self.base_url = _base(bot.get("base_url") or DEFAULT_BASE)
        self.model = bot.get("model") or DEFAULT_MODEL

    def _headers(self) -> dict:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    async def test(self) -> dict:
        if not self.api_key:
            raise ProviderError("還沒填 Gemini API Key。", kind="auth")
        async with httpx.AsyncClient(timeout=25) as client:
            try:
                r = await client.get(f"{self.base_url}/models", headers=self._headers())
            except httpx.HTTPError as exc:
                raise ProviderError(f"連不上 Gemini API（{type(exc).__name__}）。",
                                    kind="network") from exc
        if r.status_code in (401, 403, 400):
            raise ProviderError("Gemini API Key 無效（HTTP "
                                f"{r.status_code}）：{error_message_from_body(r.text)}", kind="auth")
        if r.status_code >= 400:
            raise ProviderError(friendly_http_error(r.status_code, r.text), kind="http")
        models: list[str] = []
        try:
            for m in r.json().get("models", []):
                name = (m.get("name") or "").split("/")[-1]
                if name:
                    models.append(name)
        except (ValueError, AttributeError):
            pass
        detail = f"連線成功：{len(models)} 個模型可用。" if models else "連線成功。"
        if models and self.model not in models:
            detail += f" 注意：清單中沒有 {self.model}。"
        return {"ok": True, "detail": detail, "info": {"models": models[:10]}}

    async def stream(self, ctx: ReplyContext):
        if not self.api_key:
            raise ProviderError("還沒填 Gemini API Key。", kind="auth")
        body: dict = {"contents": _contents(ctx.messages, ctx.attachments)}
        if ctx.system_prompt:
            body["systemInstruction"] = {"parts": [{"text": ctx.system_prompt}]}
        url = (f"{self.base_url}/models/{self.model}:streamGenerateContent"
               "?alt=sse")
        timeout = httpx.Timeout(self.settings.api_timeout, connect=20)
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                async with client.stream("POST", url, headers=self._headers(), json=body) as r:
                    if r.status_code >= 400:
                        raw = (await r.aread()).decode("utf-8", "replace")
                        if r.status_code in (401, 403):
                            raise ProviderError("Gemini API Key 無效（HTTP "
                                                f"{r.status_code}）。", kind="auth")
                        if r.status_code == 400:
                            raise ProviderError(
                                "Gemini 拒絕請求：" + error_message_from_body(raw), kind="http")
                        raise ProviderError(friendly_http_error(r.status_code, raw), kind="http")
                    async for line in r.aiter_lines():
                        if ctx.cancelled():
                            return
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data:
                            continue
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        for cand in chunk.get("candidates") or []:
                            for part in (cand.get("content") or {}).get("parts") or []:
                                text = part.get("text")
                                if isinstance(text, str) and text:
                                    yield text
                                inline = part.get("inlineData") or part.get("inline_data")
                                if isinstance(inline, dict) and inline.get("data"):
                                    mime = inline.get("mimeType") or inline.get("mime_type") \
                                        or "image/png"
                                    ext = {"image/png": ".png", "image/jpeg": ".jpg",
                                           "image/webp": ".webp"}.get(mime, ".bin")
                                    try:
                                        raw = base64.b64decode(inline["data"])
                                    except Exception:
                                        continue
                                    await ctx.emit_attachment(raw, f"generated{ext}", mime)
            except httpx.HTTPError as exc:
                raise ProviderError(f"Gemini 連線中斷（{type(exc).__name__}）。",
                                    kind="network") from exc
