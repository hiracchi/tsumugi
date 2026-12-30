"""bot とブリッジの間の通信の形式(docs/AGENT_HUB.md 5.3 節)。

1 接続につき 1 要求。要求も応答も、改行で終わる 1 行の JSON。改行まで届いていない要求は、
ブリッジは実行しない。
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tsumugi.core.hub.backend import ApprovalMode, ErrorReason, WorkState

VERSION = 1
MAX_REQUEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 32_000  # 指示と回答
MAX_MESSAGE_CHARS = 200_000  # 返事
MAX_PROMPT_CHARS = 4_000
MAX_CHOICES = 20
MAX_CHOICE_CHARS = 200
MAX_LOG_CHARS = 20_000
MIN_TOKEN_BYTES = 32
BACKEND_NAME = "orca"

# ブリッジが返すエラーコード。先頭の 5 つは docs/AGENT_HUB.md 2.4 節の表のもの
ErrorCode = Literal[
    "unsupported_operation",
    "unknown_session",
    "prompt_not_open",
    "outcome_unknown",
    "backend_error",
    "offline",  # ブリッジから外部に接続できず、届いていない
    "unauthorized",
    "busy",
    "rate_limited",
    "bad_request",
    "unknown_workspace",
    "session_limit",
]

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
ExternalId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:@-]{1,128}$")]
Cursor = Annotated[str, StringConstraints(pattern=r"^[!-~]{1,256}$")]
WorkspaceKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEXT_CHARS)]


class _Strict(BaseModel):
    # 余分な項目と、型の違う値(文字列の数値など)は拒否する
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Request(_Strict):
    v: Literal[1]
    token: str = Field(repr=False)
    op: str
    params: dict[str, Any]


class NoParams(_Strict):
    pass


class StartParams(_Strict):
    workspace_key: WorkspaceKey
    # 使うエージェントは、ブリッジの設定が決める。呼び出し側は指定できない
    agent: None
    instruction: Text
    request_id: Identifier


class SendParams(_Strict):
    external_id: ExternalId
    text: Text
    request_id: Identifier


class AnswerParams(_Strict):
    external_id: ExternalId
    prompt_id: ExternalId
    text: Text


class DecideParams(_Strict):
    external_id: ExternalId
    prompt_id: ExternalId
    allow: bool


class RefParams(_Strict):
    external_id: ExternalId


class ResumeParams(_Strict):
    external_id: ExternalId
    request_id: Identifier


class EventsParams(_Strict):
    external_id: ExternalId
    after: Cursor | None


class LogParams(_Strict):
    external_id: ExternalId
    limit: Annotated[int, Field(ge=0, le=MAX_LOG_CHARS)]


PARAMS: dict[str, type[_Strict]] = {
    "capabilities": NoParams,
    "start": StartParams,
    "send": SendParams,
    "answer": AnswerParams,
    "decide": DecideParams,
    "interrupt": RefParams,
    "stop": RefParams,
    "resume": ResumeParams,
    "status": RefParams,
    "events": EventsParams,
    "read_log": LogParams,
}


# ---- 応答(bot 側は、ブリッジの応答も検査する) ----


class CapabilitiesModel(_Strict):
    approval: ApprovalMode
    question: bool
    interrupt: bool
    stop: bool
    resume: bool
    log: bool
    event_stream: bool


class PromptModel(_Strict):
    prompt_id: ExternalId
    kind: Literal["question", "approval"]
    text: Annotated[str, StringConstraints(max_length=MAX_PROMPT_CHARS)]
    choices: list[Annotated[str, StringConstraints(max_length=MAX_CHOICE_CHARS)]] = Field(
        max_length=MAX_CHOICES
    )
    complete: bool


class EventModel(_Strict):
    cursor: Cursor
    state: WorkState
    message: Annotated[str, StringConstraints(max_length=MAX_MESSAGE_CHARS)] | None
    prompt: PromptModel | None
    note: Literal["rejected"] | None = None


class RefModel(_Strict):
    external_id: ExternalId


class EventsModel(_Strict):
    events: list[EventModel]


class LogModel(_Strict):
    text: Annotated[str, StringConstraints(max_length=MAX_LOG_CHARS)]


class ErrorModel(_Strict):
    code: ErrorCode
    reason: ErrorReason | None = None


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("キーが重複しています")
    return result


def decode(line: bytes) -> dict[str, Any]:
    """1 行の JSON を読む。壊れた形は ValueError。"""
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except RecursionError as e:
        raise ValueError("入れ子が深すぎます") from e
    if not isinstance(value, dict):
        raise ValueError("オブジェクトではありません")
    return value


def encode(value: dict[str, Any]) -> bytes:
    # 制御文字は JSON の中でエスケープされるので、1 行になる
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8", "replace") + b"\n"
