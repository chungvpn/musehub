"""OpenAI-compatible chat provider (OpenAI, NVIDIA NIM, OpenRouter, LM Studio,
Ollama's /v1, any gateway that speaks /chat/completions)."""

from __future__ import annotations

import json

import httpx

from .base import BaseProvider, ProviderError, ReplyContext
from .textutil import friendly_http_error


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

    async def stream(self, ctx: ReplyContext):
        if not self.api_key:
            raise ProviderError("還沒填 API Key。", kind="auth")
        if not self.model:
            raise ProviderError("還沒填模型名稱。", kind="config")
        messages = [{"role": "system", "content": ctx.system_prompt}]
        for m in ctx.messages:
            messages.append({"role": m["role"], "content": m["content"]})
        payload = {"model": self.model, "messages": messages, "stream": True}
        timeout = httpx.Timeout(self.settings.api_timeout, connect=20)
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
                            yield text
            except httpx.HTTPError as exc:
                raise ProviderError(f"API 連線中斷（{type(exc).__name__}）。",
                                    kind="network") from exc
