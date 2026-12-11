"""OpenAI-compatible chat provider (OpenAI, NVIDIA NIM, OpenRouter, LM Studio,
Ollama's /v1, any gateway that speaks /chat/completions)."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path

import httpx

from .base import BaseProvider, ProviderError, ReplyContext
from .textutil import friendly_http_error

MAX_INLINE_IMAGE = 8 * 1024 * 1024
MAX_TEXT_ATTACHMENT = 12000


def _endpoint(base_url: str) -> str:
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _models_endpoint(base_url: str) -> str:
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base + "/models"


class OpenAICompatProvider(BaseProvider):
    kind = "openai"

    def __init__(self, bot: dict, settings):
        super().__init__(bot, settings)
        self.api_key = bot.get("secret") or ""
        self.base_url = bot.get("base_url") or "https://api.openai.com/v1"
        self.model = bot.get("model") or ""

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def test(self) -> dict:
        if not self.api_key:
            raise ProviderError("還沒填 API Key。", kind="auth")
        if not self.model:
            raise ProviderError("還沒填模型名稱（例如 gpt-4o-mini）。", kind="config")
        url = _models_endpoint(self.base_url)
        async with httpx.AsyncClient(timeout=25) as client:
            try:
                r = await client.get(url, headers=self._headers())
            except httpx.HTTPError as exc:
                raise ProviderError(f"連不上 API（{type(exc).__name__}）。請確認網址。",
                                    kind="network") from exc
        if r.status_code in (401, 403):
            raise ProviderError("API Key 無效或沒有權限（HTTP "
                                f"{r.status_code}）。", kind="auth")
        if r.status_code == 404:
            return {"ok": True, "detail": "伺服器有回應，但不支援 /models 端點；"
                                          "實際回覆以聊天測試為準。", "info": {"status": 404}}
        if r.status_code >= 400:
            raise ProviderError(friendly_http_error(r.status_code, r.text), kind="http")
        models = []
        try:
            models = [m.get("id") for m in (r.json().get("data") or [])][:50]
        except (ValueError, AttributeError):
            pass
        detail = f"連線成功：{len(models)} 個模型可用。" if models else "連線成功。"
        if models and self.model and self.model not in models:
            detail += f" 注意：清單中沒有 {self.model}，仍可儲存。"
        return {"ok": True, "detail": detail, "info": {"models": models[:10]}}

    def _attachment_blocks(self, attachments: list[dict]) -> tuple[list[dict], list[str]]:
        """Inline images as data URLs and text files as text; note the rest."""
        blocks: list[dict] = []
        notes: list[str] = []
        for att in attachments or []:
            path = att.get("path")
            if not path:
                continue
            try:
                data = Path(path).read_bytes()
            except OSError:
                notes.append(f"（附件 {att.get('name')} 讀取失敗）")
                continue
            mime = att.get("mime") or mimetypes.guess_type(att.get("name") or "")[0] \
                or "application/octet-stream"
            name = att.get("name") or "附件"
            if att.get("kind") == "image" and mime.startswith("image/"):
                if len(data) <= MAX_INLINE_IMAGE:
                    b64 = base64.b64encode(data).decode("ascii")
                    blocks.append({"type": "image_url",
                                   "image_url": {"url": f"data:{mime};base64,{b64}"}})
                else:
                    notes.append(f"（圖片 {name} 太大，未內嵌）")
            elif mime.startswith("text/") or mime in ("application/json", "text/markdown"):
                text = data.decode("utf-8", "replace")[:MAX_TEXT_ATTACHMENT]
                blocks.append({"type": "text",
                               "text": f"[附件 {name}]\n{text}"})
            else:
                notes.append(f"（附件 {name}，{mime}，{len(data)} bytes，未內嵌）")
        if notes:
            blocks.append({"type": "text", "text": "\n".join(notes)})
        return blocks, notes

    async def stream(self, ctx: ReplyContext):
        if not self.api_key:
            raise ProviderError("還沒填 API Key。", kind="auth")
        if not self.model:
            raise ProviderError("還沒填模型名稱。", kind="config")
        messages = [{"role": "system", "content": ctx.system_prompt}]
        last_user = max((i for i, m in enumerate(ctx.messages) if m["role"] == "user"),
                        default=-1)
        for i, m in enumerate(ctx.messages):
            content: object = m["content"]
            if i == last_user and ctx.attachments:
                blocks, _notes = self._attachment_blocks(ctx.attachments)
                if blocks:
                    content = ([{"type": "text", "text": m["content"]}] + blocks
                               if m["content"] else blocks)
            messages.append({"role": m["role"], "content": content})
        payload = {"model": self.model, "messages": messages, "stream": True}
        timeout = httpx.Timeout(self.settings.api_timeout, connect=20)
        full = ""
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                async with client.stream("POST", _endpoint(self.base_url),
                                         headers=self._headers(), json=payload) as r:
                    if r.status_code >= 400:
                        body = (await r.aread()).decode("utf-8", "replace")
                        if r.status_code in (401, 403):
                            raise ProviderError("API Key 無效或已過期（HTTP "
                                                f"{r.status_code}）。", kind="auth")
                        raise ProviderError(friendly_http_error(r.status_code, body),
                                            kind="http")
                    async for line in r.aiter_lines():
                        if ctx.cancelled():
                            return
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data in ("", "[DONE]"):
                            if data == "[DONE]":
                                return
                            continue
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        text = delta.get("content")
                        if isinstance(text, str) and text:
                            full += text
                            yield text
                        # Some gateways attach generated images to a delta.
                        for img in delta.get("images") or []:
                            url = (img.get("url") or (img.get("image_url") or {}).get("url")
                                   if isinstance(img, dict) else "")
                            if url:
                                await self._save_image_url(ctx, url)
            except httpx.HTTPError as exc:
                raise ProviderError(f"API 連線中斷（{type(exc).__name__}）。",
                                    kind="network") from exc
        await self._save_images_in_text(ctx, full)

    async def _save_images_in_text(self, ctx: ReplyContext, text: str) -> None:
        """Keep images a model embeds in its reply (data URI or markdown URL)."""
        uris = set(re.findall(r"data:image/[^;\s)]+;base64,[A-Za-z0-9+/=]+", text))
        for uri in list(uris)[:4]:
            await self._save_data_uri(ctx, uri)
        urls = {m.group(1) for m in re.finditer(
            r"!\[[^\]]*\]\((https?://[^\s)]+)\)", text)}
        for url in list(urls)[:4]:
            await self._save_image_url(ctx, url)

    async def _save_data_uri(self, ctx: ReplyContext, uri: str) -> None:
        try:
            header, b64 = uri.split(",", 1)
            mime = header[5:].split(";", 1)[0] or "image/png"
            data = base64.b64decode(b64)
        except Exception:
            return
        ext = mimetypes.guess_extension(mime) or ".png"
        await ctx.emit_attachment(data, f"generated{ext}", mime)

    async def _save_image_url(self, ctx: ReplyContext, url: str) -> None:
        if not url.startswith(("http://", "https://")) or not ctx.add_attachment:
            return
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                r = await client.get(url)
                if r.status_code >= 400 or len(r.content) > 15 * 1024 * 1024:
                    return
                mime = r.headers.get("content-type", "image/png").split(";")[0]
                if not mime.startswith("image/"):
                    return
                name = url.rsplit("/", 1)[-1].split("?", 1)[0] or "generated.png"
                if "." not in name:
                    name += mimetypes.guess_extension(mime) or ".png"
                await ctx.emit_attachment(r.content, name, mime)
        except httpx.HTTPError:
            return
