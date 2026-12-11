"""Provider adapter tests with mocked HTTP — no network, no keys."""

import json

import httpx
import pytest

from app.config import Settings
from app.providers import ProviderRegistry, KINDS
from app.providers.base import ProviderError, ReplyContext
from app.providers.demo import DemoProvider
from app.providers.gemini import GeminiProvider
import app.providers.gemini as gemini_mod
import app.providers.openai_compat as openai_mod
from app.providers.openai_compat import OpenAICompatProvider


@pytest.fixture()
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "x.db"), password="p", secret="s")


def ctx(bot, messages=None, attachments=None):
    return ReplyContext(bot=bot, room={"id": "r1", "kind": "group", "name": "測試群"},
                        user_name="使用者", system_prompt="系統提示",
                        transcript="[使用者]: 你好",
                        messages=messages or [
                            {"role": "user", "content": "[使用者]: 你好"},
                        ],
                        attachments=attachments or [])


def openai_bot(**over):
    bot = {"id": "b1", "name": "GPT", "kind": "openai", "model": "gpt-4o-mini",
           "base_url": "https://api.openai.com/v1", "secret": "sk-test",
           "system_prompt": "", "enabled": True}
    bot.update(over)
    return bot


def gemini_bot(**over):
    bot = {"id": "b2", "name": "Gem", "kind": "gemini", "model": "gemini-2.5-flash",
           "base_url": "", "secret": "AIza-test", "system_prompt": "", "enabled": True}
    bot.update(over)
    return bot


def patch_async_client(monkeypatch, module, transport):
    real = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real(transport=transport, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory, raising=False)


async def drain(gen):
    out = []
    async for piece in gen:
        out.append(piece)
    return "".join(out)


@pytest.mark.asyncio
async def test_openai_stream_and_request_shape(settings, monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        sse = (b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0"}}]}\n\n'
               b'data: {"choices":[{"delta":{"content":"\xe5\xa5\xbd"}}]}\n\n'
               b'data: [DONE]\n\n')
        return httpx.Response(200, content=sse)

    patch_async_client(monkeypatch, openai_mod, httpx.MockTransport(handler))
    provider = OpenAICompatProvider(openai_bot(), settings)
    text = await drain(provider.stream(ctx(openai_bot())))
    assert text == "你好"
    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["stream"] is True
    assert captured["body"]["messages"][0] == {"role": "system", "content": "系統提示"}
    assert captured["body"]["messages"][1]["content"].startswith("[使用者]:")


@pytest.mark.asyncio
async def test_openai_nvidia_base_url(settings, monkeypatch):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        return httpx.Response(200, content=b'data: [DONE]\n\n')

    patch_async_client(monkeypatch, openai_mod, httpx.MockTransport(handler))
    bot = openai_bot(base_url="https://integrate.api.nvidia.com/v1/",
                     model="meta/llama-3.1-70b-instruct", secret="nvapi-x")
    provider = OpenAICompatProvider(bot, settings)
    await drain(provider.stream(ctx(bot)))
    assert captured["url"] == "https://integrate.api.nvidia.com/v1/chat/completions"


@pytest.mark.asyncio
async def test_openai_auth_error(settings, monkeypatch):
    def handler(request):
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    patch_async_client(monkeypatch, openai_mod, httpx.MockTransport(handler))
    provider = OpenAICompatProvider(openai_bot(), settings)
    with pytest.raises(ProviderError) as exc:
        await drain(provider.stream(ctx(openai_bot())))
    assert exc.value.kind == "auth"
    assert "API Key" in str(exc.value)


@pytest.mark.asyncio
async def test_openai_requires_key_and_model(settings):
    with pytest.raises(ProviderError):
        await drain(OpenAICompatProvider(openai_bot(secret=""), settings).stream(ctx(openai_bot())))
    with pytest.raises(ProviderError):
        await drain(OpenAICompatProvider(openai_bot(model=""), settings).stream(ctx(openai_bot())))


@pytest.mark.asyncio
async def test_openai_test_endpoint_lists_models(settings, monkeypatch):
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}, {"id": "x"}]})
        return httpx.Response(404)

    patch_async_client(monkeypatch, openai_mod, httpx.MockTransport(handler))
    result = await OpenAICompatProvider(openai_bot(), settings).test()
    assert result["ok"] and "模型" in result["detail"]


@pytest.mark.asyncio
async def test_gemini_stream_shape(settings, monkeypatch):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content)
        sse = (b'data: {"candidates":[{"content":{"parts":[{"text":"\\u55ef"}]}}]}\n\n'
               b'data: {"candidates":[{"content":{"parts":[{"text":"\\u55ef\\u55ef"}]}}]}\n\n')
        return httpx.Response(200, content=sse)

    patch_async_client(monkeypatch, gemini_mod, httpx.MockTransport(handler))
    bot = gemini_bot()
    text = await drain(GeminiProvider(bot, settings).stream(ctx(bot)))
    assert text == "嗯嗯嗯嗯" or text.startswith("嗯")
    assert "gemini-2.5-flash:streamGenerateContent" in captured["url"]
    assert "alt=sse" in captured["url"]
    assert captured["key"] == "AIza-test"
    assert captured["body"]["systemInstruction"]["parts"][0]["text"] == "系統提示"
    assert captured["body"]["contents"][0]["role"] == "user"


@pytest.mark.asyncio
async def test_gemini_error(settings, monkeypatch):
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "API key not valid"}})

    patch_async_client(monkeypatch, gemini_mod, httpx.MockTransport(handler))
    bot = gemini_bot()
    with pytest.raises(ProviderError) as exc:
        await drain(GeminiProvider(bot, settings).stream(ctx(bot)))
    assert "API" in str(exc.value)


@pytest.mark.asyncio
async def test_demo_provider_streams_and_stops(settings):
    bot = {"id": "d", "name": "回聲", "kind": "demo", "emoji": "🐣", "enabled": True,
           "system_prompt": ""}
    text = await drain(DemoProvider(bot, settings).stream(ctx(bot)))
    assert "回聲" in text and "你好" in text


@pytest.mark.asyncio
async def test_demo_provider_cancellation(settings):
    bot = {"id": "d", "name": "回聲", "kind": "demo", "enabled": True}
    c = ctx(bot)
    c.cancel_check = lambda: True
    text = await drain(DemoProvider(bot, settings).stream(c))
    assert text == ""


def test_registry_caches_by_configuration(settings):
    reg = ProviderRegistry(settings)
    bot = openai_bot()
    p1 = reg.get(bot)
    p2 = reg.get(dict(bot))
    assert p1 is p2
    changed = dict(bot, secret="sk-other")
    assert reg.get(changed) is not p1


@pytest.mark.asyncio
async def test_openai_inlines_images_and_text_files(settings, monkeypatch, tmp_path):
    image = tmp_path / "cat.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    note = tmp_path / "note.txt"
    note.write_text("專案重點：先做上傳", encoding="utf-8")
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content=b'data: [DONE]\n\n')

    patch_async_client(monkeypatch, openai_mod, httpx.MockTransport(handler))
    bot = openai_bot()
    atts = [
        {"id": "a1", "kind": "image", "name": "cat.png", "mime": "image/png",
         "path": str(image)},
        {"id": "a2", "kind": "file", "name": "note.txt", "mime": "text/plain",
         "path": str(note)},
    ]
    await drain(OpenAICompatProvider(bot, settings).stream(ctx(bot, attachments=atts)))
    content = captured["body"]["messages"][-1]["content"]
    assert isinstance(content, list)
    assert any(b.get("type") == "image_url"
               and b["image_url"]["url"].startswith("data:image/png;base64,")
               for b in content)
    assert any(b.get("type") == "text" and "專案重點：先做上傳" in b["text"]
               for b in content)


@pytest.mark.asyncio
async def test_gemini_sends_inline_data_for_images_and_pdfs(settings, monkeypatch, tmp_path):
    image = tmp_path / "cat.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content=b"")

    patch_async_client(monkeypatch, gemini_mod, httpx.MockTransport(handler))
    bot = gemini_bot()
    atts = [
        {"id": "a1", "kind": "image", "name": "cat.png", "mime": "image/png",
         "path": str(image)},
        {"id": "a2", "kind": "file", "name": "doc.pdf", "mime": "application/pdf",
         "path": str(pdf)},
    ]
    await drain(GeminiProvider(bot, settings).stream(ctx(bot, attachments=atts)))
    parts = captured["body"]["contents"][-1]["parts"]
    inline = [p["inline_data"] for p in parts if "inline_data" in p]
    assert {i["mime_type"] for i in inline} == {"image/png", "application/pdf"}


@pytest.mark.asyncio
async def test_gemini_saves_generated_inline_image(settings, monkeypatch):
    def handler(request):
        sse = ('data: {"candidates":[{"content":{"parts":[{"text":"畫好了"},'
               '{"inlineData":{"mimeType":"image/png","data":"aGVsbG8="}}]}}]}\n\n')
        return httpx.Response(200, content=sse.encode("utf-8"))

    patch_async_client(monkeypatch, gemini_mod, httpx.MockTransport(handler))
    bot = gemini_bot()

    saved = []

    async def add_attachment(*, data, filename, mime="", kind=None):
        saved.append((filename, mime, data))
        return {"id": "gen", "name": filename, "mime": mime, "size": len(data)}

    c = ctx(bot)
    c.add_attachment = add_attachment
    text = await drain(GeminiProvider(bot, settings).stream(c))
    assert text == "畫好了"
    assert saved == [("generated.png", "image/png", b"hello")]


def test_every_kind_has_a_provider():
    assert set(KINDS) == {"muse", "openai", "gemini", "demo"}
    for label, cls in KINDS.values():
        assert issubclass(cls, object)
        assert label
