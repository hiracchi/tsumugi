"""ToolGate: ツールを実行する唯一の入口(docs/DESIGN.md 2.4 節、4.2 節)。

AgentLoop は MCPManager を直接呼ばず、必ず `ToolGate.run` を通す。レベルの解決、通知、承認、
実行直前の再判定、監査、本文ログを、ここでまとめて行う。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections.abc import Awaitable, Callable, Container
from dataclasses import dataclass
from typing import Literal

from tsumugi.core.approval import (
    ApprovalChannel,
    ApprovalService,
    TaskSlots,
    canonical_arguments,
    describe_targets,
)
from tsumugi.core.audit import AuditLog, mask_secrets, split_tool_args
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.isolation import UserPaths
from tsumugi.core.levels import LevelDecision, ToolLevels
from tsumugi.core.store.db import uncancellable
from tsumugi.core.types import Level, ToolCall, ToolContext, ToolResult

logger = logging.getLogger(__name__)

ToolExecutor = Callable[[ToolCall], Awaitable[ToolResult]]
Status = Literal["executed", "failed", "forbidden", "denied", "timeout", "unavailable"]

_MAX_ROUNDS = 3  # 実行直前の再判定でレベルが上がったときに、承認をやり直す回数の上限
# 作業ディレクトリを書き換えるツール。同じユーザーの分は直列に実行する
_WORKSPACE_WRITERS = frozenset(
    {
        "filesystem.write_file",
        "filesystem.edit_file",
        "filesystem.move_file",
        "filesystem.create_directory",
        "code-interpreter.run",  # コードは作業ディレクトリに自由に書ける
    }
)
_MESSAGES: dict[Status, str] = {
    "forbidden": "このツールは禁止されています",
    "denied": "承認されませんでした",
    "timeout": "時間内に承認されなかったため、実行しませんでした",
    "unavailable": "承認できる admin がいないか、承認待ちが上限のため、実行しませんでした",
}


# この状態を記録したら、その呼び出しの記録は終わり
_TERMINAL = frozenset(
    {"forbidden", "denied", "timeout", "unavailable", "cancelled", "not_executed",
     "success", "failed"}
)  # fmt: skip


@dataclass
class _Trail:
    """1 回の呼び出しの記録の進み具合(取り消されたときに、cancelled を補う)。"""

    call: ToolCall
    with_args: bool = False  # 引数を記録できる形か(検査を通ったか)
    level: Level | None = None
    closed: bool = False


@dataclass(frozen=True)
class ToolOutcome:
    status: Status
    level: Level
    result: ToolResult  # LLM に返す内容


class ToolGate:
    def __init__(
        self,
        *,
        levels: ToolLevels,
        approvals: ApprovalService,
        audit: AuditLog,
        bodylog: BodyLog,
        authorizer: Authorizer,
        paths: UserPaths,
    ) -> None:
        self._levels = levels
        self._approvals = approvals
        self._audit = audit
        self._bodylog = bodylog
        self._auth = authorizer
        self._paths = paths
        self._write_locks: dict[str, asyncio.Lock] = {}

    async def _record(
        self,
        call: ToolCall,
        context: ToolContext,
        level: Level | None,
        status: str,
        *,
        reason: str | None = None,
        duration_ms: int | None = None,
        with_args: bool = True,
        trail: _Trail | None = None,
    ) -> None:
        plain, hashed = split_tool_args(call) if with_args else ({}, {})
        if reason is not None:
            plain["reason"] = reason
        if trail is not None and status in _TERMINAL:
            trail.closed = True  # record は、始めれば取り消されても書き終える
        await self._audit.record(
            "tool_call",
            principal=context.requester,
            name=self._auth.name_of(context.requester),
            platform=context.platform,
            channel_id=context.channel_id,
            task_id=context.task_id,
            tool=mask_secrets(call.name)[:128],  # 名前は LLM の出力
            level=level,
            status=status,
            duration_ms=duration_ms,
            plain=plain,
            hashed=hashed,
        )

    def _refuse(self, status: Status, level: Level) -> ToolOutcome:
        return ToolOutcome(status, level, ToolResult(_MESSAGES[status], is_error=True))

    async def skip(self, call: ToolCall, context: ToolContext, reason: str) -> None:
        """実行しないことにした呼び出しを、監査ログと本文ログに残す。"""
        try:
            arguments, with_args = canonical_arguments(call.arguments), True
        except (ValueError, TypeError, RecursionError):
            arguments, with_args = "(不正な引数)", False

        async def write() -> None:
            await self._bodylog.write(
                context.task_id,
                "tool_args",
                f"{call.name}\n{arguments}",
                principal=context.requester,
            )
            await self._record(
                call, context, None, "not_executed", reason=reason, with_args=with_args
            )

        await uncancellable(write())

    async def run(
        self,
        call: ToolCall,
        context: ToolContext,
        adapter: ApprovalChannel,
        execute: ToolExecutor,
        *,
        slots: TaskSlots | None = None,
        available: Container[str] | None = None,
    ) -> ToolOutcome:
        """`available` を渡すと、その一覧(LLM に提供したツール)にないものは実行しない。"""
        trail = _Trail(call)
        try:
            return await self._run(call, context, adapter, execute, slots, available, trail)
        except asyncio.CancelledError:
            if not trail.closed:
                await self._record(
                    trail.call,
                    context,
                    trail.level,
                    "cancelled",
                    with_args=trail.with_args,
                    trail=trail,
                )
            raise

    async def _run(
        self,
        call: ToolCall,
        context: ToolContext,
        adapter: ApprovalChannel,
        execute: ToolExecutor,
        slots: TaskSlots | None,
        available: Container[str] | None,
        trail: _Trail,
    ) -> ToolOutcome:
        task = asyncio.current_task()
        cancelling = task.cancelling() if task else 0
        try:
            original = canonical_arguments(call.arguments)
        except (ValueError, TypeError, RecursionError):
            await self._record(
                call,
                context,
                Level.L4,
                "forbidden",
                reason="不正な引数",
                with_args=False,
                trail=trail,
            )
            return self._refuse("forbidden", Level.L4)
        trail.with_args = True
        if (
            self._auth.role_of(context.requester) is None
            or context.platform != adapter.platform
            or not context.requester.startswith(f"{context.platform}:")
        ):
            await self._record(
                call,
                context,
                Level.L4,
                "forbidden",
                reason="依頼者が許可されていない",
                trail=trail,
            )
            return self._refuse("forbidden", Level.L4)

        # 呼び出し側があとで引数を書き換えても影響しないように、複製を使う
        snapshot = ToolCall(call.server, call.name, copy.deepcopy(call.arguments))
        workspace = self._paths.workspace(context.requester)
        target = self._levels.normalize(snapshot, workspace=workspace)
        trail.call = target
        await self._bodylog.write(
            context.task_id,
            "tool_args",
            f"{target.name}\n{canonical_arguments(target.arguments)}",
            principal=context.requester,
        )
        decision = self._levels.resolve(target, workspace=workspace)
        if available is not None and call.name not in available:
            decision = LevelDecision(Level.L4, "提供していないツール")
        trail.level = decision.level
        await self._record(target, context, decision.level, "resolved", reason=decision.reason)

        notified = False
        for _ in range(_MAX_ROUNDS):
            level = trail.level = decision.level
            if level >= Level.L4:
                await self._record(
                    target, context, level, "forbidden", reason=decision.reason, trail=trail
                )
                return self._refuse("forbidden", level)

            approval_id: str | None = None
            if level >= Level.L2:
                request = self._approvals.build_request(
                    ToolCall(target.server, target.name, copy.deepcopy(target.arguments)),
                    level,
                    context,
                )
                answer = await self._approvals.handle(adapter, context, request, slots=slots)
                if answer.decision != "approved":
                    await self._record(target, context, level, answer.decision, trail=trail)
                    return self._refuse(answer.decision, level)
                approval_id = request.approval_id
            elif level == Level.L1 and not notified:
                # 通知できない場合は実行しない(例外をそのまま上げる)
                try:
                    await adapter.send(
                        context.channel_id,
                        f"ツールを実行します: {target.name} {describe_targets(target)}".rstrip(),
                        thread_id=context.thread_id,
                    )
                except Exception:
                    await self._record(
                        target,
                        context,
                        level,
                        "not_executed",
                        reason="実行の通知に失敗",
                        trail=trail,
                    )
                    raise
                notified = True

            # 同じユーザーの書き込みは直列化し、再判定と実行の間に割り込まれないようにする
            lock = (
                self._write_locks.setdefault(context.requester, asyncio.Lock())
                if target.name in _WORKSPACE_WRITERS
                else asyncio.Lock()
            )
            async with lock:
                try:
                    changed = canonical_arguments(call.arguments) != original
                except (ValueError, TypeError, RecursionError):
                    changed = True
                if changed:
                    await self._record(
                        target, context, level, "denied", reason="引数が変更された", trail=trail
                    )
                    return self._refuse("denied", level)
                decision = self._levels.resolve(target, workspace=workspace)
                if decision.level > level:
                    continue
                if approval_id is not None and not self._approvals.consume(
                    approval_id, target, context=context, level=decision.level
                ):
                    await self._record(
                        target, context, level, "denied", reason="承認が無効", trail=trail
                    )
                    return self._refuse("denied", level)
                # 通知などの途中で取り消しを握りつぶされていたら、実行しない
                if task is not None and task.cancelling() > cancelling:
                    raise asyncio.CancelledError
                return await self._execute(target, context, level, execute, trail, cancelling)

        await self._record(
            target, context, decision.level, "denied", reason="再判定が収束しない", trail=trail
        )
        return self._refuse("denied", decision.level)

    async def _execute(
        self,
        call: ToolCall,
        context: ToolContext,
        level: Level,
        execute: ToolExecutor,
        trail: _Trail,
        cancelling: int,
    ) -> ToolOutcome:
        await self._record(call, context, level, "started")
        start = time.monotonic()
        status: Status = "executed"
        try:
            result = await execute(ToolCall(call.server, call.name, copy.deepcopy(call.arguments)))
        except Exception as e:
            logger.exception("ツールの実行に失敗しました: %s", mask_secrets(call.name))
            result = ToolResult(f"ツールの実行に失敗しました({type(e).__name__})", is_error=True)
        if result.is_error:
            status = "failed"
        duration_ms = int((time.monotonic() - start) * 1000)

        async def record_result() -> None:
            await self._record(
                call,
                context,
                level,
                "failed" if result.is_error else "success",
                duration_ms=duration_ms,
                trail=trail,
            )
            await self._bodylog.write(
                context.task_id, "tool_result", result.content, principal=context.requester
            )

        # 実行した事実と結果は、直後に取り消されても両方残す
        await uncancellable(record_result())
        # 実行中の取り消しを握りつぶされていたら、結果を記録したうえで取り消す
        task = asyncio.current_task()
        if task is not None and task.cancelling() > cancelling:
            raise asyncio.CancelledError
        return ToolOutcome(status, level, result)
