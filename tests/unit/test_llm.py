from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from google.genai import types

from tests.fakes.llm import FakeLLM, text
from tsumugi.config.models import LLMConfig
from tsumugi.core.llm.base import ImagePart, LLMError, LLMMessage, LLMToolCall, ToolSpec
from tsumugi.core.llm.gemini import GeminiProvider
from tsumugi.core.llm.openai_compat import OpenAICompatProvider
from tsumugi.core.llm.presets import LLMSession, Preset, PresetRegistry, build_providers

SPEC = ToolSpec("a__b", "説明", {"type": "object"})
HISTORY = [
    LLMMessage("system", "s"),
    LLMMessage("user", "u", images=(ImagePart("image/png", b"png"),)),
    LLMMessage("assistant", "", tool_calls=(LLMToolCall("c1", "a__b", {"x": 1}),)),
    LLMMessage("tool", "r1", tool_call_id="c1", name="a__b"),
    LLMMessage("tool", "r2", tool_call_id="c2", name="a__b"),
    LLMMessage("assistant", "", tool_calls=(LLMToolCall("c3", "a__b", "壊れた"),)),
]


def config(**extra: Any) -> LLMConfig:
    data: dict[str, Any] = {
        "default_preset": "fast",
        "presets": {
            "fast": {"provider": "local", "model": "m"},
            "cloud": {"provider": "g", "model": "c", "cloud": True},
        },
        "providers": {
            "local": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"},
            "g": {"kind": "gemini", "api_key_env": "K"},
        },
        "cloud_requires_admin_approval": False,
        "allow_cloud_fallback": True,
        "fallback_preset": "cloud",
    }
    data.update(extra)
    return LLMConfig.model_validate(data)


def provider(handler: Any) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        "http://llm.example.com/v1/", "secret-key", transport=httpx.MockTransport(handler)
    )


async def chat(p: Any, tools: list[ToolSpec] | None = None) -> Any:
    return await p.chat(HISTORY, [SPEC] if tools is None else tools, model="m", timeout_sec=1)


async def test_openai_request_and_reply() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        calls = [
            {"id": "i", "function": {"name": "a__b", "arguments": '{"x": 2}'}},
            {"function": {"name": "a__b", "arguments": "{broken"}},
        ]
        return httpx.Response(
            200, json={"choices": [{"message": {"content": None, "tool_calls": calls}}]}
        )

    p = provider(handler)
    reply = await chat(p)
    await p.close()
    assert reply.text == ""
    assert reply.tool_calls[0].arguments == {"x": 2}
    assert reply.tool_calls[1].arguments == "{broken"
    assert reply.tool_calls[1].id.startswith("call_")
    assert str(seen[0].url) == "http://llm.example.com/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer secret-key"
    body = json.loads(seen[0].content)
    assert body["tools"][0]["function"]["name"] == "a__b"
    assert body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png")
    assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"x": 1}'
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": "r1"}
    assert body["messages"][5]["tool_calls"][0]["function"]["arguments"] == "壊れた"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="secret body"),
        httpx.Response(302, headers={"location": "https://evil.example.com"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": 1}}]}),
        httpx.Response(
            200,
            json={"choices": [{"message": {"tool_calls": [{"function": {"name": 1}}]}}]},
        ),
    ],
)
async def test_openai_errors(response: httpx.Response) -> None:
    p = provider(lambda request: response)
    with pytest.raises(LLMError) as error:
        await chat(p, [])
    assert "secret" not in str(error.value)


async def test_openai_connection_error_and_timeout() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200)

    with pytest.raises(LLMError, match="接続できません"):
        await chat(provider(refuse))
    with pytest.raises(LLMError, match="時間内"):
        await provider(slow).chat(HISTORY, [], model="m", timeout_sec=0.01)


class FakeGenai:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self.aio = SimpleNamespace(models=self, aclose=self.aclose)

    async def generate_content(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == "slow":
            await asyncio.sleep(10)
        return self.result

    async def aclose(self) -> None:
        self.closed = True


def gemini_response(*parts: types.Part) -> Any:
    content = types.Content(role="model", parts=list(parts))
    return SimpleNamespace(candidates=[SimpleNamespace(content=content)])


async def test_gemini_request_and_reply() -> None:
    client = FakeGenai(
        gemini_response(
            types.Part(text="考え中", thought=True),
            types.Part(text="答え"),
            types.Part(function_call=types.FunctionCall(name="a__b", args={"x": 1})),
        )
    )
    p = GeminiProvider("key", client=client)
    reply = await chat(p)
    assert reply.text == "答え"
    assert reply.tool_calls[0].arguments == {"x": 1}
    sent = client.requests[0]
    assert sent["config"].automatic_function_calling.disable is True
    assert sent["config"].system_instruction == "s"
    assert [c.role for c in sent["contents"]] == ["user", "model", "user", "model"]
    assert len(sent["contents"][2].parts) == 2  # 連続するツール結果はまとめる
    # 応答そのもの(thought_signature を含む)を、そのまま返す
    await p.chat([LLMMessage("assistant", "", raw=reply.raw)], [], model="m", timeout_sec=1)
    assert client.requests[1]["contents"] == [reply.raw]
    assert client.requests[1]["config"].tools is None
    await p.close()
    assert client.closed


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (RuntimeError("secret"), "Gemini"),
        (SimpleNamespace(candidates=None), "空"),
        ("slow", "時間内"),
    ],
)
async def test_gemini_errors(result: Any, expected: str) -> None:
    p = GeminiProvider("key", client=FakeGenai(result))
    with pytest.raises(LLMError, match=expected) as error:
        await p.chat(HISTORY, [], model="m", timeout_sec=0.01)
    assert "secret" not in str(error.value)


async def test_build_providers_without_network() -> None:
    providers = build_providers(config(), {"K": "dummy-key"})
    assert [p.kind for p in providers.values()] == ["openai_compat", "gemini"]
    for p in providers.values():
        await p.close()


def test_registry_and_fallback_rules() -> None:
    registry = PresetRegistry(config())
    assert registry.get(None).name == "fast"
    with pytest.raises(KeyError):
        registry.get("none")
    fast = registry.get("fast")
    assert registry.fallback_for(fast, has_images=False) == registry.get("cloud")
    assert registry.fallback_for(fast, has_images=True) is None  # 行き先が画像を扱えない
    assert registry.fallback_for(registry.get("cloud"), has_images=False) is None
    for extra in (
        {"cloud_requires_admin_approval": True},
        {"allow_cloud_fallback": False, "fallback_preset": None},
        {"fallback_preset": None},
    ):
        assert PresetRegistry(config(**extra)).fallback_for(fast, has_images=False) is None


@pytest.mark.parametrize(
    "extra",
    [{"fallback_preset": "fast"}, {"fallback_preset": "none"}, {"allow_cloud_fallback": False}],
)
def test_fallback_config_is_validated(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="fallback_preset"):
        config(**extra)


async def test_session_fallback_needs_notice() -> None:
    registry = PresetRegistry(config())
    local, cloud = FakeLLM(LLMError("a"), LLMError("b")), FakeLLM(text("c"), LLMError("d"))

    async def refuse(preset: Preset) -> None:
        raise OSError("通知できない")

    async def accept(preset: Preset) -> None:
        return None

    def session(notice: Any) -> LLMSession:
        return LLMSession(
            registry,
            {"local": local, "g": cloud},
            registry.get("fast"),
            has_images=False,
            on_fallback=notice,
        )

    with pytest.raises(OSError, match="通知できない"):
        await session(refuse).chat([], [], may_fallback=True)
    assert cloud.calls == []
    switched = session(accept)
    assert (await switched.chat([], [], may_fallback=True)).text == "c"
    assert switched.preset.name == "cloud"
    local.script = [LLMError("e")]
    with pytest.raises(LLMError, match="d"):
        await session(accept).chat([], [], may_fallback=True)


def test_gemini_preset_must_be_marked_cloud() -> None:
    presets = {"fast": {"provider": "g", "model": "m"}}
    with pytest.raises(ValueError, match="cloud: true"):
        config(presets=presets, fallback_preset=None)


async def test_openai_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """内容が、環境変数のプロキシ(設定していない先)へ送られないこと。"""
    hits: list[str] = []

    async def serve(name: str) -> asyncio.Server:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            hits.append(name)
            await reader.read(65536)
            body = b'{"choices": [{"message": {"content": "ok"}}]}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body)
                + body
            )
            await writer.drain()
            writer.close()

        return await asyncio.start_server(handle, "127.0.0.1", 0)

    llm, proxy = await serve("llm"), await serve("proxy")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}")
    p = OpenAICompatProvider(f"http://127.0.0.1:{llm.sockets[0].getsockname()[1]}/v1")
    try:
        assert (await p.chat([], [], model="m", timeout_sec=5)).text == "ok"
    finally:
        await p.close()
        llm.close()
        proxy.close()
    assert hits == ["llm"]


async def test_openai_does_not_follow_redirects() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "llm.example.com":
            return httpx.Response(307, headers={"location": "http://other.example.com/x"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "leaked"}}]})

    with pytest.raises(LLMError, match="307"):
        await chat(provider(handler), [])
    assert seen == ["llm.example.com"]
