"""外部エージェント実行役の抽象と型定義(docs/AGENT_HUB.md 2.2 節)。

core 層のため、チャット基盤(discord や adapters)には依存しない。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol

WorkState = Literal[
    "starting",
    "running",
    "waiting_input",
    "waiting_approval",
    "idle",
    "failed",
    "stopped",
    "unknown",
]
ApprovalMode = Literal[
    "internal",  # 実行役の中で tsumugi の ToolGate が承認する(AgentLoop)
    "relay",  # 外部の承認要求を中継して答える
    "deny_only",  # 通知と拒否だけ。許可は外部の画面(Orca)
    "none",  # 中継できない。外部の画面で答える
]


# 失敗の理由コード。固定の集合だけで、外部の文章は入れない
ErrorReason = Literal[
    "trust_prompt",
    "not_ready",
    "not_submitted",
    "input_mismatch",
    "terminal_create_failed",
    "terminal_missing",
    "orca_unavailable",
    "orca_unclear",
    "not_idle",
    "session_limit",
    "unknown_workspace",
    "rate_limited",
    "unauthorized",
    "busy",
]


class BackendError(Exception):
    """バックエンド操作の失敗を表す基底例外。"""

    def __init__(self, *args: object, reason: ErrorReason | None = None) -> None:
        super().__init__(*args)
        self.reason: ErrorReason | None = reason


class UnsupportedOperationError(BackendError):
    """Capabilities で対応していない操作が呼ばれたとき。"""


class UnknownSessionError(BackendError):
    """存在しない、または別バックエンドの SessionRef が渡されたとき。"""


class PromptNotOpenError(BackendError):
    """対象のプロンプトが開いていない、または種類が異なるとき。"""


class BackendOfflineError(BackendError):
    """外部やブリッジに接続できず、要求は届いていないとき。"""


class OutcomeUnknownError(BackendError):
    """要求が届いたか分からないとき。呼び出し側は自動で再送しない。"""


@dataclass(frozen=True)
class Capabilities:
    approval: ApprovalMode
    question: bool  # 質問を受け取り、回答できる
    interrupt: bool  # 実行中の作業だけを中断できる
    stop: bool  # セッションを終了できる
    resume: bool  # 終了や切断の後に、同じ文脈で再開できる
    log: bool  # 直近のログを取得できる
    event_stream: bool  # 出来事を受け取れる(False ならポーリング)


@dataclass(frozen=True)
class SessionRef:
    backend: str
    external_id: str  # 外部側の ID(run_id、dispatch の ID など)


@dataclass(frozen=True)
class PendingPrompt:
    prompt_id: str  # 外部側の ID。回答は必ずこれに結び付ける
    kind: Literal["question", "approval"]
    text: str  # 信用しない文字列(5.4 節)
    choices: tuple[str, ...] = ()
    complete: bool = False  # 対象の操作の全体を含むか。False なら承認画面に明記する


@dataclass(frozen=True)
class BackendEvent:
    cursor: str  # 再接続時に、ここから後を取り直す
    state: WorkState
    message: str | None = None
    prompt: PendingPrompt | None = None
    note: Literal["rejected"] | None = None


class AgentBackend(Protocol):
    """外部エージェントの実行役の境界(docs/AGENT_HUB.md 2.2 節)。

    呼び出し側と実装の約束:
    - 対応していない操作(`Capabilities` が `False`、または `approval` が非対応)は呼ばない。
    - `decide` は「今回だけ許可(`allow=True`)」か「拒否(`allow=False`)」だけを扱う。
      `approval` が `"deny_only"` のバックエンドには `allow=True` を渡さない。
    - `request_id` は再送による二重実行を防ぐための ID で、外部側に仕組みがなければ、
      結果が不明なときに呼び出し側は自動で再送しない。
    - 外部やブリッジに接続できず要求が届いていないときは `BackendOfflineError`、要求が届いたか
      分からないときは `OutcomeUnknownError` を送出する(`OutcomeUnknownError` では呼び出し側は
      自動で再送しない)。
    - `events` の `after` は、その cursor より後の出来事を順に返す(`None` なら先頭から返す)。
      `events()` は、その時点でたまっている出来事を返して終わる(待ち続けない)。繰り返し呼ぶのは
      `SessionManager` の役目。
    """

    name: str

    async def capabilities(self) -> Capabilities: ...
    async def start(
        self,
        *,
        workspace_key: str,
        agent: str | None,
        instruction: str,
        request_id: str,
    ) -> SessionRef: ...
    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None: ...
    async def answer(self, ref: SessionRef, prompt_id: str, text: str) -> None: ...
    async def decide(self, ref: SessionRef, prompt_id: str, *, allow: bool) -> None: ...
    async def interrupt(self, ref: SessionRef) -> None: ...
    async def stop(self, ref: SessionRef) -> None: ...
    async def resume(self, ref: SessionRef, *, request_id: str) -> SessionRef: ...
    async def status(self, ref: SessionRef) -> BackendEvent: ...
    def events(self, ref: SessionRef, *, after: str | None) -> AsyncIterator[BackendEvent]: ...
    async def read_log(self, ref: SessionRef, *, limit: int) -> str: ...
