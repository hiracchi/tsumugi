"""OpenAI 互換の Chat Completions API(Ollama、vLLM、LM Studio、OpenAI など)。

リダイレクトは追わず、環境変数のプロキシも使わない(内容が、設定していない先へ送られないように)。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import uuid
from typing import Any

import httpx

from tsumugi.core.llm.base import LLMError, LLMMessage, LLMReply, LLMToolCall, ToolSpec


def _encode(message: LLMMessage) -> dict[str, Any]:
    if message.role == "tool":
        return {"role": "tool", "tool_call_id": message.tool_call_id, "content": message.content}
    content: Any = message.content
    if message.images:
        content = [{"type": "text", "text": message.content}]
        for image in message.images:
            url = f"data:{image.mime};base64,{base64.b64encode(image.data).decode('ascii')}"
            content.append({"type": "image_url", "image_url": {"url": url}})
    out: dict[str, Any] = {"role": message.role, "content": content}
    if message.tool_calls:
        out["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": call.arguments
                    if isinstance(call.arguments, str)
                    else json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in message.tool_calls
        ]
    return out


def _decode_call(data: Any) -> LLMToolCall:
    function = data["function"]
    name = function["name"]
    if not isinstance(name, str):
        raise TypeError("name")
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        # 解析できない文字列は、そのまま ToolGate に拒否させる
        with contextlib.suppress(ValueError, RecursionError):
            arguments = json.loads(arguments or "{}")
    return LLMToolCall(str(data.get("id") or f"call_{uuid.uuid4().hex}"), name, arguments)


class OpenAICompatProvider:
    kind = "openai_compat"

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=None,  # chat の timeout_sec で打ち切る
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    async def chat(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
        *,
        model: str,
        timeout_sec: float,
    ) -> LLMReply:
        body: dict[str, Any] = {"model": model, "messages": [_encode(m) for m in messages]}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        # サロゲートは UTF-8 にできないので、置き換える
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        try:
            async with asyncio.timeout(timeout_sec):
                response = await self._client.post(
                    self._url, content=payload, headers={"Content-Type": "application/json"}
                )
        except TimeoutError:
            raise LLMError("LLM の応答が時間内にありません") from None
        except httpx.HTTPError as e:
            raise LLMError(f"LLM に接続できません({type(e).__name__})") from e
        if response.status_code != 200:
            raise LLMError(f"LLM がエラーを返しました(HTTP {response.status_code})")
        try:
            message = response.json()["choices"][0]["message"]
            text = message.get("content") or ""
            if not isinstance(text, str):
                raise TypeError("content")
            calls = tuple(_decode_call(c) for c in message.get("tool_calls") or ())
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError) as e:
            raise LLMError("LLM の応答の形式が不正です") from e
        return LLMReply(text, calls)

    async def close(self) -> None:
        await self._client.aclose()
