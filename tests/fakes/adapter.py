"""FakeAdapter: 送信内容を記録し、承認ボタンの押下をテストから注入できる(7.2 節)。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from tsumugi.adapters.base import InboundHandler
from tsumugi.core.types import (
    ApprovalRequest,
    ApprovalResult,
    InboundMessage,
    MessageRef,
    PrincipalId,
)

# PDF 処理の上限（30秒）より長くする。条件がそろえばすぐ終わるので成功時の所要時間は変わらない。
WAIT_SEC = 60


@dataclass
class PendingApproval:
    request: ApprovalRequest
    eligible: frozenset[PrincipalId]
    future: asyncio.Future[ApprovalResult]

    def click(self, principal: PrincipalId, *, approve: bool = True) -> bool:
        """ボタンを押す。資格のない人のクリックは無視して False を返す。"""
        if principal not in self.eligible or self.future.done():
            return False
        decision = ApprovalResult("approved" if approve else "denied", principal)
        self.future.set_result(decision)
        return True


class FakeAdapter:
    platform = "discord"
    max_message_chars = 2000

    def __init__(self) -> None:
        self.on_fatal: Callable[[], None] | None = None
        self.sent: list[tuple[str, str]] = []
        self.files: list[tuple[str, str, bytes]] = []
        self.edits: list[tuple[MessageRef, str]] = []
        self.dms: list[tuple[PrincipalId, str]] = []
        self.requests: list[PendingApproval] = []
        self.dm_files: list[tuple[PrincipalId, str, bytes]] = []
        self.dm_fails: set[PrincipalId] = set()
        self.send_error: Exception | None = None
        # 設定すると、承認要求をその場で処理する(クリックや、引数の書き換えの模擬)
        self.on_request: Callable[[PendingApproval], Awaitable[None]] | None = None
        self.handler: InboundHandler | None = None
        self._posted = asyncio.Event()
        # 全文や添付を承認者に見せられない Adapter の模擬
        self.cannot_attach = False
        # Agent Hub の操作
        self.agent_workspaces: list[str] | None = None
        self.threads: list[tuple[str, str]] = []
        self.thread_error: Exception | None = None
        self.reactions: list[tuple[str, str, str]] = []
        self.react_error: Exception | None = None

    def enable_agent_commands(self, workspaces: Sequence[str]) -> None:
        self.agent_workspaces = list(workspaces)

    async def create_thread(self, channel_id: str, name: str) -> str:
        if self.thread_error is not None:
            raise self.thread_error
        self.threads.append((channel_id, name))
        return f"{900 + len(self.threads)}"

    async def react(
        self, channel_id: str, message_id: str, emoji: str, *, thread_id: str | None = None
    ) -> None:
        if self.react_error is not None:
            raise self.react_error
        self.reactions.append((thread_id or channel_id, message_id, emoji))

    async def start(self, handler: InboundHandler) -> None:
        self.handler = handler

    async def stop(self) -> None:
        self.handler = None

    async def receive(self, msg: InboundMessage) -> None:
        assert self.handler is not None
        await self.handler(msg)

    def _ref(self, channel_id: str, thread_id: str | None) -> MessageRef:
        return MessageRef(self.platform, channel_id, str(len(self.sent)), thread_id)

    async def send(self, channel_id: str, text: str, *, thread_id: str | None = None) -> MessageRef:
        if self.send_error is not None:
            raise self.send_error
        # Discord と同じく、スレッドがあればスレッドに投稿する
        self.sent.append((thread_id or channel_id, text))
        return self._ref(channel_id, thread_id)

    async def edit(self, ref: MessageRef, text: str) -> None:
        self.edits.append((ref, text))

    async def send_file(
        self,
        channel_id: str,
        filename: str,
        data: bytes,
        *,
        thread_id: str | None = None,
        caption: str | None = None,
    ) -> MessageRef:
        self.files.append((channel_id, filename, data))
        return self._ref(channel_id, thread_id)

    async def send_dm(self, principal: PrincipalId, text: str) -> bool:
        if principal in self.dm_fails:
            return False
        self.dms.append((principal, text))
        return True

    async def send_dm_file(self, principal: PrincipalId, filename: str, data: bytes) -> bool:
        if principal in self.dm_fails:
            return False
        self.dm_files.append((principal, filename, data))
        return True

    def mention(self, principal: PrincipalId) -> str:
        return f"<@{principal.partition(':')[2]}>"

    async def request_approval(
        self,
        channel_id: str,
        request: ApprovalRequest,
        *,
        eligible: frozenset[PrincipalId],
        thread_id: str | None = None,
    ) -> ApprovalResult:
        if self.cannot_attach and (request.full_text is not None or request.files):
            return ApprovalResult("denied")  # 契約: 添えられなければ、承認を求めずに拒否する
        pending = PendingApproval(request, eligible, asyncio.get_running_loop().create_future())
        self.requests.append(pending)
        self._posted.set()
        if self.on_request is not None:
            await self.on_request(pending)
        return await pending.future

    async def next_request(self, count: int = 1) -> PendingApproval:
        """`count` 件目の承認要求が出るまで待つ。"""
        async with asyncio.timeout(WAIT_SEC):
            while len(self.requests) < count:
                self._posted.clear()
                await self._posted.wait()
        return self.requests[count - 1]
