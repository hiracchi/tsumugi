"""Adapter の境界(docs/DESIGN.md 2.3 節、6.2 節)。実装は「基盤との入出力」だけを担う。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from tsumugi.core.approval import ApprovalChannel
from tsumugi.core.types import InboundMessage, MessageRef, PrincipalId


class AdapterStartError(Exception):
    """Adapter の起動に失敗したとき。"""


class InboundHandler(Protocol):
    async def __call__(self, msg: InboundMessage) -> None: ...


class Adapter(ApprovalChannel, Protocol):
    """`ApprovalChannel`(send、send_dm、request_approval、mention)に、入出力の操作を足したもの。

    実装の注意:
    - `request_approval` は、`eligible` にない人のクリックを無視し(ephemeral で理由を返す)、
      資格のある人が最初に押した結果を返す。
    - `request.full_text` があるとき(`summary` は途中を省略している)と、`request.files` が
      あるときは、**承認者に見える形で全文とすべてのファイルを添える**。添えられなければ
      (大きすぎる、送れないなど)、承認を求めずに `denied` を返す。
    - `send` などは、本文中の `@everyone` やメンションが発火しないようにする
      (`mention` で作ったものを除く)。
    """

    max_message_chars: int
    on_fatal: Callable[[], None] | None
    """復旧できない切断の通知先。起動前に設定する。"""

    async def start(self, handler: InboundHandler) -> None:
        """接続して、受信を `handler` に渡し始める。準備ができたら戻る(受信は裏で続ける)。"""
        ...

    async def stop(self) -> None: ...

    async def edit(self, ref: MessageRef, text: str) -> None: ...

    async def send_file(
        self,
        channel_id: str,
        filename: str,
        data: bytes,
        *,
        thread_id: str | None = None,
        caption: str | None = None,
    ) -> MessageRef: ...

    async def send_dm_file(self, principal: PrincipalId, filename: str, data: bytes) -> bool:
        """本人だけに見えるファイル(本文ログなど)を送る。失敗したら False。"""
        ...


class HubAdapter(Adapter, Protocol):
    """Agent Hub を組み込むときにだけ必要な操作(docs/AGENT_HUB.md 3.1 節)。"""

    def enable_agent_commands(self, workspaces: Sequence[str]) -> None:
        """`/tg agent` を登録する。`start` より前に呼ぶ。呼ばなければ、コマンドは増えない。"""
        ...

    async def create_thread(self, channel_id: str, name: str) -> str:
        """チャンネルにスレッドを作り、その ID を返す。"""
        ...

    async def react(
        self, channel_id: str, message_id: str, emoji: str, *, thread_id: str | None = None
    ) -> None:
        """メッセージにリアクションを付ける。付けられなければ例外。"""
        ...
