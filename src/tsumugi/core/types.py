"""core の境界で使う共通の型(docs/DESIGN.md 6.2 節)。チャット基盤には依存しない。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Literal

PrincipalId = str  # "discord:0000000000000000003" のような基盤名付きの文字列

# 主体 ID の形式の定義(設定の検証と認可で共通)。基盤名に `_` を許さないのは、
# ファイル名にしたとき(`:` → `_`)に、異なる ID が同じ名前にならないようにするため
_PRINCIPAL_RE = re.compile(r"[a-z][a-z0-9-]*:[A-Za-z0-9_.-]{1,64}")


def is_valid_principal(principal: str) -> bool:
    return _PRINCIPAL_RE.fullmatch(principal) is not None


class Level(IntEnum):
    """承認レベル(4.2 節)。大きいほど厳しい。"""

    L0 = 0  # 自動
    L1 = 1  # 通知
    L2 = 2  # 本人確認
    L3 = 3  # admin 承認
    L4 = 4  # 禁止


@dataclass(frozen=True)
class Attachment:
    filename: str
    size: int
    content_type: str | None
    fetch: Callable[[], Awaitable[bytes]]  # 取得は遅延させる


@dataclass(frozen=True)
class InboundMessage:
    """Adapter が受信を正規化したもの。

    `channel_id` は許可チャンネルと照合する値なので、スレッド内の投稿では**親チャンネル**の ID を
    入れ、スレッドは `thread_id` に入れる。DM は `is_dm=True`、それ以外は `guild_id` を必ず入れる
    (どちらもない場合は拒否される)。
    """

    platform: str
    principal: PrincipalId
    channel_id: str
    thread_id: str | None
    message_id: str
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    command: str | None = None  # /tg のサブコマンド。None はメンションなど(ai 扱い)
    args: dict[str, Any] = field(default_factory=dict)
    guild_id: str | None = None
    is_dm: bool = False


@dataclass(frozen=True)
class ToolCall:
    server: str
    name: str  # "filesystem.write_file"(server を含む完全名)
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class ToolContext:
    """ツール呼び出しを行うタスクの文脈。"""

    task_id: str
    requester: PrincipalId
    platform: str
    channel_id: str
    thread_id: str | None = None
    cloud: bool = False  # クラウド LLM のタスク(ツール結果が外部に送られる)
    # DM のタスク(承認ボタンを依頼者しか見られない)。渡し忘れないように必須にする
    is_dm: bool = field(kw_only=True)


@dataclass(frozen=True)
class MessageRef:
    platform: str
    channel_id: str
    message_id: str
    thread_id: str | None = None


@dataclass(frozen=True)
class ApprovalFile:
    """承認者が中身を確認するためのファイル(クラウドに送る添付など)。"""

    filename: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class ApprovalRequest:
    approval_id: str
    task_id: str
    requester: PrincipalId
    call: ToolCall
    level: Level
    summary: str  # 承認画面に表示する内容。code-interpreter はコード全文
    args_hash: str  # 引数と `files` の中身に結び付く
    timeout_sec: float
    # `summary` で省略した場合の、省略のない全文。省略がなければ None
    full_text: str | None = None
    files: tuple[ApprovalFile, ...] = ()


Decision = Literal["approved", "denied", "timeout", "unavailable"]


@dataclass(frozen=True)
class ApprovalResult:
    decision: Decision
    approver: PrincipalId | None = None
