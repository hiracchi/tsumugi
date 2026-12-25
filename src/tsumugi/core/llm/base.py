"""LLM の抽象(docs/DESIGN.md 6.2 節)。プロバイダごとの形式は、各実装の中に閉じる。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol


class LLMError(Exception):
    """プロバイダの呼び出しに失敗した(接続、時間切れ、HTTP エラー、応答の形式)。

    メッセージには、キーや応答の本文を入れない。
    """


@dataclass(frozen=True)
class ImagePart:
    mime: str
    data: bytes


@dataclass(frozen=True)
class LLMToolCall:
    id: str
    name: str  # LLM に見せた名前(`server__tool`)
    arguments: Any  # 通常は dict。解析できなければ元の値(ToolGate が拒否する)


@dataclass(frozen=True)
class LLMMessage:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    images: tuple[ImagePart, ...] = ()
    tool_calls: tuple[LLMToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None  # role が tool のときのツール名
    raw: object = None  # プロバイダの応答そのもの(同じプロバイダに返すときに使う)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema


@dataclass(frozen=True)
class LLMReply:
    text: str
    tool_calls: tuple[LLMToolCall, ...] = ()
    raw: object = None


class LLMProvider(Protocol):
    kind: str

    async def chat(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSpec],
        *,
        model: str,
        timeout_sec: float,
    ) -> LLMReply:
        """失敗は LLMError にする。取り消し(CancelledError)は、そのまま伝える。"""
        ...

    async def close(self) -> None: ...
