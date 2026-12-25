"""Gemini(google-genai)。SDK の自動関数呼び出しは使わない(ツールは ToolGate だけが実行する)。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from google import genai
from google.genai import types

from tsumugi.core.llm.base import LLMError, LLMMessage, LLMReply, LLMToolCall, ToolSpec


def _contents(messages: list[LLMMessage]) -> tuple[str, list[types.Content]]:
    system: list[str] = []
    contents: list[types.Content] = []
    responses: list[types.Part] = []  # 連続するツール結果は、1 つの Content にまとめる

    def flush() -> None:
        if responses:
            contents.append(types.Content(role="user", parts=list(responses)))
            responses.clear()

    for message in messages:
        if message.role == "system":
            system.append(message.content)
            continue
        if message.role == "tool":
            responses.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        name=message.name or "", response={"result": message.content}
                    )
                )
            )
            continue
        flush()
        if message.role == "assistant" and isinstance(message.raw, types.Content):
            contents.append(message.raw)  # thought_signature を含めて、そのまま返す
            continue
        parts: list[types.Part] = []
        if message.content:
            parts.append(types.Part(text=message.content))
        for image in message.images:
            parts.append(types.Part.from_bytes(data=image.data, mime_type=image.mime))
        for call in message.tool_calls:
            args = call.arguments if isinstance(call.arguments, dict) else {}
            parts.append(types.Part(function_call=types.FunctionCall(name=call.name, args=args)))
        role = "model" if message.role == "assistant" else "user"
        contents.append(types.Content(role=role, parts=parts or [types.Part(text="")]))
    flush()
    return "\n\n".join(system), contents


class GeminiProvider:
    kind = "gemini"

    def __init__(self, api_key: str, *, client: Any = None) -> None:
        self._client = client or genai.Client(api_key=api_key, vertexai=False)

    async def chat(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
        *,
        model: str,
        timeout_sec: float,
    ) -> LLMReply:
        try:
            system, contents = _contents(messages)
            declarations = [
                types.FunctionDeclaration(
                    name=t.name, description=t.description, parameters_json_schema=t.parameters
                )
                for t in tools
            ]
            config = types.GenerateContentConfig(
                system_instruction=system or None,
                tools=[types.Tool(function_declarations=declarations)] if declarations else None,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            async with asyncio.timeout(timeout_sec):
                response = await self._client.aio.models.generate_content(
                    model=model, contents=contents, config=config
                )
            candidates = response.candidates or []
            content = candidates[0].content if candidates else None
            if content is None:
                raise LLMError("LLM の応答が空です(安全フィルターなど)")
            text: list[str] = []
            calls: list[LLMToolCall] = []
            for part in content.parts or []:
                if part.function_call is not None:
                    fc = part.function_call
                    call_id = fc.id or f"call_{uuid.uuid4().hex}"
                    calls.append(LLMToolCall(call_id, fc.name or "", dict(fc.args or {})))
                elif part.text and not part.thought:
                    text.append(part.text)
        except LLMError:
            raise
        except TimeoutError:
            raise LLMError("LLM の応答が時間内にありません") from None
        except Exception as e:  # SDK の例外は種類が多いので、まとめて LLM の失敗にする
            raise LLMError(f"Gemini の呼び出しに失敗しました({type(e).__name__})") from e
        return LLMReply("".join(text), tuple(calls), raw=content)

    async def close(self) -> None:
        await self._client.aio.aclose()
