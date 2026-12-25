"""Adapter の境界(docs/DESIGN.md 2.3 節、6.2 節)。実装は「基盤との入出力」だけを担う。"""

from __future__ import annotations

from typing import Protocol

from tsumugi.core.approval import ApprovalChannel
from tsumugi.core.types import InboundMessage, MessageRef


class InboundHandler(Protocol):
    async def __call__(self, msg: InboundMessage) -> None: ...


class Adapter(ApprovalChannel, Protocol):
    """`ApprovalChannel`(send、send_dm、request_approval、mention)に、入出力の操作を足したもの。

    実装の注意:
    - `request_approval` は、`eligible` にない人のクリックを無視し(ephemeral で理由を返す)、
      資格のある人が最初に押した結果を返す。
    - `send` などは、本文中の `@everyone` やメンションが発火しないようにする
      (`mention` で作ったものを除く)。
    """

    max_message_chars: int

    async def start(self, handler: InboundHandler) -> None: ...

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
