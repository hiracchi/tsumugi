"""FakeLLM: 応答を順に返し、呼ばれた内容を記録する(7.2 節)。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from tsumugi.core.llm.base import LLMError, LLMMessage, LLMReply, LLMToolCall, ToolSpec


def text(value: str) -> LLMReply:
    return LLMReply(value)


def tool(name: str, **arguments: Any) -> LLMReply:
    """`server.tool` を 1 回呼ぶ応答。"""
    return LLMReply("", (LLMToolCall(uuid.uuid4().hex, name.replace(".", "__"), arguments),))


@dataclass
class Call:
    messages: list[LLMMessage]
    tools: list[ToolSpec]
    model: str
    timeout_sec: float


Step = LLMReply | Exception | Callable[[Call], LLMReply] | asyncio.Event


class FakeLLM:
    """`script` を順に使う。Event は、セットされるまで待ってから次へ進む。

    台本が尽きたら "done" を返す。
    """

    kind = "fake"

    def __init__(self, *script: Step) -> None:
        self.script: list[Step] = list(script)
        self.calls: list[Call] = []
        self.started = asyncio.Event()
        self.closed = False

    async def chat(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
        *,
        model: str,
        timeout_sec: float,
    ) -> LLMReply:
        call = Call(list(messages), list(tools), model, timeout_sec)
        self.calls.append(call)
        self.started.set()
        while self.script:
            step = self.script.pop(0)
            if isinstance(step, asyncio.Event):
                await step.wait()
                continue
            if isinstance(step, LLMError | Exception):
                raise step
            if isinstance(step, LLMReply):
                return step
            return step(call)
        return LLMReply("done")

    async def close(self) -> None:
        self.closed = True
