"""ApprovalService: 承認の資格判定、要求、記録、1 回限りの消費(docs/DESIGN.md 4.2 節)。

チャット基盤には `ApprovalChannel`、タスクキューには `TaskSlots` の Protocol 経由で依存する。
Adapter の実装を信用せず、資格とタイムアウトは core でも判定する。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from tsumugi.core.audit import AuditLog, mask_secrets, split_tool_args
from tsumugi.core.auth import Authorizer
from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.types import (
    ApprovalFile,
    ApprovalRequest,
    ApprovalResult,
    Decision,
    Level,
    MessageRef,
    PrincipalId,
    ToolCall,
    ToolContext,
)

logger = logging.getLogger(__name__)

_HEAD_CHARS = 800
_TAIL_CHARS = 400
# 承認する対象そのものなので、省略しない引数
_NEVER_TRUNCATE = frozenset({"path", "source", "destination", "url", "command", "remote_path",
                             "local_path"})  # fmt: skip


class ApprovalChannel(Protocol):
    """承認と通知に必要な Adapter の操作。"""

    platform: str

    async def send(
        self, channel_id: str, text: str, *, thread_id: str | None = None
    ) -> MessageRef: ...

    async def send_dm(self, principal: PrincipalId, text: str) -> bool: ...

    async def request_approval(
        self,
        channel_id: str,
        request: ApprovalRequest,
        *,
        eligible: frozenset[PrincipalId],
        thread_id: str | None = None,
    ) -> ApprovalResult: ...

    def mention(self, principal: PrincipalId) -> str: ...


class TaskSlots(Protocol):
    """承認待ちのあいだ、実行スロットを手放すための TaskQueue の操作(2.5 節)。"""

    def release_slot(self, task_id: str) -> None: ...

    async def reacquire_slot(self, task_id: str) -> None: ...


# ---- 引数の正規化と表示 ----

_MAX_DEPTH = 32  # これより深い入れ子は、再帰の上限に達しうるので拒否する


def _raise_if_cancelled(baseline: int) -> None:
    """取り消しを途中で握りつぶされていたら、あらためて取り消す。"""
    task = asyncio.current_task()
    if task is not None and task.cancelling() > baseline:
        raise asyncio.CancelledError


def _check_json(value: Any, depth: int = 0) -> None:
    """JSON として一意に表せる値だけを許す(そうでないとハッシュで区別できない)。"""
    if depth > _MAX_DEPTH:
        raise ValueError("ツールの引数に使えない深さの入れ子です")
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("ツールの引数に使えない文字(サロゲート)があります") from None
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for v in value:
            _check_json(v, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for k, v in value.items():
            _check_json(k, depth + 1)
            _check_json(v, depth + 1)
        return
    raise ValueError(f"ツールの引数に使えない値です: {type(value).__name__}")


def canonical_arguments(arguments: dict[str, Any]) -> str:
    if not isinstance(arguments, dict):
        raise ValueError("ツールの引数に使えない形式です(名前と値の組にしてください)")
    _check_json(arguments)
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# 直後の U+FE0F(絵文字として表示する指定)を、そのまま表示してよい記号の範囲
_EMOJI_BASE = re.compile(
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa\u231a-\u23fa\u24c2"
    "\u25aa-\u25fe\u2600-\u27bf\u2934\u2935\u2b05-\u2b55\u3030\u303d\u3297\u3299"
    "\U0001f000-\U0001faff]"
)


def _is_emoji_selector(text: str, index: int) -> bool:
    """`text[index]` が、絵文字の直後の U+FE0F か。"""
    if text[index] != "\ufe0f" or index == 0:
        return False
    base = text[index - 1]
    if base in "0123456789#*":  # キーキャップ(1️⃣ など)
        return text[index + 1 : index + 2] == "\u20e3"
    return _EMOJI_BASE.fullmatch(base) is not None


def visible(text: str, *, strict: bool = False) -> str:
    """制御文字や書式文字を見える形にして、表示の偽装を防ぐ。

    絵文字の直後の U+FE0F だけは、そのまま残す。`strict=True` は例外を設けない
    (パスや URL など、見た目が同じ別の対象を区別する必要があるもの)。
    """

    def show(index: int, c: str) -> str:
        if not strict and _is_emoji_selector(text, index):
            return c
        code = ord(c)
        invisible = (
            code in {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}
            or 0x180B <= code <= 0x180F
            or 0xFE00 <= code <= 0xFE0F
            or 0xE0100 <= code <= 0xE01EF
        )
        if not invisible and (
            c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        ):
            return c
        if code <= 0xFFFF:
            return f"\\u{code:04x}"
        code -= 0x10000
        return f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}"

    return "".join(show(i, c) for i, c in enumerate(text))


def shorten(text: str, head: int = _HEAD_CHARS, tail: int = _TAIL_CHARS) -> str:
    if len(text) <= head + tail:
        return text
    return f"{text[:head]}\n…({len(text) - head - tail} 文字を省略)…\n{text[-tail:]}"


def describe_call(call: ToolCall, *, full_code: bool = True, truncate: bool = True) -> str:
    """承認画面に表示する引数。続きの行は字下げして、別の引数に見えないようにする。

    `truncate=False` は、どの引数も省略しない(全文をファイルで見せるとき)。
    """
    lines: list[str] = []
    # LLM が引数の順序を決めるため、対象を示す引数を先にする。
    items = sorted(call.arguments.items(), key=lambda item: item[0] not in _NEVER_TRUNCATE)
    for key, value in items:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        keep = (
            not truncate
            or key in _NEVER_TRUNCATE
            or (full_code and call.server == "code-interpreter" and key == "code")
        )
        if not keep:
            text = shorten(text)
        name = visible(key, strict=True).replace("\n", "\\u000a").replace("\t", "\\u0009")
        shown = visible(text, strict=key in _NEVER_TRUNCATE)
        lines.append(f"{name}: " + shown.replace("\n", "\n    "))
    return "\n".join(lines)


def describe_targets(call: ToolCall) -> str:
    """通知用: 対象を示す引数だけを、秘密をマスクして短くする(本文は載せない)。"""
    plain, _ = split_tool_args(call)
    return ", ".join(
        f"{k}={shorten(mask_secrets(visible(str(v), strict=True)), 200, 50)}".replace("\n", " ")
        for k, v in plain.items()
    )


# ---- ApprovalService ----


@dataclass
class _Progress:
    """承認 1 件の記録の進み具合(取り消されたときに、欠けた記録を補う)。"""

    opened: bool = False  # approvals に行を作り始めた
    closed: bool = False  # 結果の記録を始めた(始めれば必ず終わる)


@dataclass(frozen=True)
class _Grant:
    args_hash: str
    level: Level


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ApprovalService:
    def __init__(
        self,
        store: Store,
        audit: AuditLog,
        authorizer: Authorizer,
        *,
        allow_self_approval: bool,
        timeout_sec: float = 300,
        max_awaiting: int = 5,
        notify_window_sec: float = 600,
        notify_max_per_window: int = 5,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._audit = audit
        self._auth = authorizer
        self._allow_self = allow_self_approval
        self._timeout = timeout_sec
        self._max_awaiting = max_awaiting
        self._window = notify_window_sec
        self._window_max = notify_max_per_window
        self._clock = clock
        self._monotonic = monotonic
        self._awaiting = 0
        self._grants: dict[str, _Grant] = {}
        self._notified: dict[tuple[str, str], float] = {}

    def eligible_approvers(
        self, level: Level, requester: PrincipalId, *, platform: str, is_dm: bool
    ) -> frozenset[PrincipalId]:
        """L2: 依頼者本人。L3: admin(自己承認が不可なら依頼者を除く)。

        ボタンを押せるのは、同じ基盤で、そのメッセージを見られる人だけなので、ほかの基盤の
        admin は数えない。DM では依頼者本人だけが見られる。
        """
        prefix = f"{platform}:"
        if not requester.startswith(prefix) or self._auth.role_of(requester) is None:
            return frozenset()
        if level == Level.L2:
            return frozenset({requester})
        if level == Level.L3:
            admins = frozenset(a for a in self._auth.admins() if a.startswith(prefix))
            if not self._allow_self:
                admins -= {requester}
            return admins & {requester} if is_dm else admins
        return frozenset()

    def args_hash(
        self,
        call: ToolCall,
        *,
        task_id: str,
        requester: PrincipalId,
        files: tuple[ApprovalFile, ...] = (),
    ) -> str:
        payload = json.dumps(
            [
                task_id,
                requester,
                call.server,
                call.name,
                canonical_arguments(call.arguments),
                [[f.filename, hashlib.sha256(f.data).hexdigest()] for f in files],
            ],
            ensure_ascii=False,
        )
        return self._audit.hmac_hex(payload)

    def build_request(
        self,
        call: ToolCall,
        level: Level,
        context: ToolContext,
        *,
        files: tuple[ApprovalFile, ...] = (),
    ) -> ApprovalRequest:
        summary = describe_call(call)
        full = describe_call(call, truncate=False)
        full_text = full if full != summary else None
        if context.cloud:
            summary = (
                "注意: クラウド LLM のタスクです。ツールの結果は外部に送られます。\n" + summary
            )
        return ApprovalRequest(
            approval_id=uuid.uuid4().hex,
            task_id=context.task_id,
            requester=context.requester,
            call=call,
            level=level,
            summary=summary,
            args_hash=self.args_hash(
                call, task_id=context.task_id, requester=context.requester, files=files
            ),
            timeout_sec=self._timeout,
            full_text=full_text,
            files=files,
        )

    async def _record(
        self,
        event: str,
        req: ApprovalRequest,
        context: ToolContext,
        *,
        status: str,
        approver: str | None = None,
    ) -> None:
        plain, hashed = split_tool_args(req.call)
        await self._audit.record(
            event,
            principal=req.requester,
            name=self._auth.name_of(req.requester),
            platform=context.platform,
            channel_id=context.channel_id,
            task_id=req.task_id,
            tool=req.call.name,
            level=req.level,
            approver=approver,
            status=status,
            plain=plain,
            hashed=hashed,
        )

    async def _finish_row(self, approval_id: str, decision: str, approver: str | None) -> None:
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE approvals SET decision = ?, approver = ?, decided_at = ? WHERE id = ?",
                (decision, approver, self._clock().astimezone(UTC).isoformat(), approval_id),
            )

    async def _close(
        self,
        req: ApprovalRequest,
        context: ToolContext,
        progress: _Progress,
        event: str,
        *,
        decision: str,
        status: str,
        approver: str | None = None,
    ) -> None:
        """結果を approvals と監査ログの両方に残す。取り消されても、両方とも書き終える。"""

        async def write() -> None:
            await self._finish_row(req.approval_id, decision, approver)
            await self._record(event, req, context, status=status, approver=approver)

        progress.closed = True
        await uncancellable(write())

    async def close_dangling(self) -> int:
        """結果のないまま残った承認(異常終了など)を、取り消しとして閉じる(起動時)。"""
        async with self._store.transaction() as conn:
            cur = await conn.execute(
                "UPDATE approvals SET decision = 'cancelled', decided_at = ?"
                " WHERE decision IS NULL",
                (self._clock().astimezone(UTC).isoformat(),),
            )
            return cur.rowcount

    async def handle(
        self,
        adapter: ApprovalChannel,
        context: ToolContext,
        req: ApprovalRequest,
        *,
        slots: TaskSlots | None = None,
    ) -> ApprovalResult:
        """承認を求め、結果を記録して返す。approved のときだけ、1 回限りの許可を発行する。"""
        expected = self.args_hash(
            req.call, task_id=req.task_id, requester=req.requester, files=req.files
        )
        if (
            req.level not in (Level.L2, Level.L3)
            or req.args_hash != expected
            or req.task_id != context.task_id
            or req.requester != context.requester
        ):
            raise ValueError("承認要求の内容が不正です")
        progress = _Progress()
        try:
            return await self._handle(adapter, context, req, slots, progress)
        except asyncio.CancelledError:
            if progress.opened and not progress.closed:
                await self._close(
                    req,
                    context,
                    progress,
                    "approval_denied",
                    decision="cancelled",
                    status="cancelled",
                )
            raise

    async def _insert_row(self, req: ApprovalRequest) -> None:
        async with self._store.transaction() as conn:
            await conn.execute(
                "INSERT INTO approvals (id, task_id, tool_name, level, args_hash, requester,"
                " requested_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    req.approval_id,
                    req.task_id,
                    req.call.name,
                    int(req.level),
                    req.args_hash,
                    req.requester,
                    self._clock().astimezone(UTC).isoformat(),
                ),
            )

    async def _handle(
        self,
        adapter: ApprovalChannel,
        context: ToolContext,
        req: ApprovalRequest,
        slots: TaskSlots | None,
        progress: _Progress,
    ) -> ApprovalResult:
        progress.opened = True
        await uncancellable(self._insert_row(req))
        eligible = self.eligible_approvers(
            req.level, req.requester, platform=adapter.platform, is_dm=context.is_dm
        )
        if not eligible or self._awaiting >= self._max_awaiting:
            reason = "no_approver" if not eligible else "max_awaiting"
            await self._close(
                req,
                context,
                progress,
                "approval_unavailable",
                decision="unavailable",
                status=reason,
            )
            if not eligible and req.level == Level.L3:
                await self._notify_admins(adapter, context, req)
            return ApprovalResult("unavailable")

        # await より前に数える(同時に要求が来ても上限を超えないように)
        self._awaiting += 1
        try:
            await self._record("approval_requested", req, context, status="pending")
            result = await self._ask(adapter, context, req, eligible, slots)
        finally:
            self._awaiting -= 1

        events: dict[Decision, str] = {
            "approved": "approval_granted",
            "denied": "approval_denied",
            "timeout": "approval_timeout",
            "unavailable": "approval_unavailable",
        }
        await self._close(
            req,
            context,
            progress,
            events[result.decision],
            decision=result.decision,
            status=result.decision,
            approver=result.approver,
        )
        if result.decision == "approved":
            self._grants[req.approval_id] = _Grant(req.args_hash, req.level)
        return result

    async def _ask(
        self,
        adapter: ApprovalChannel,
        context: ToolContext,
        req: ApprovalRequest,
        eligible: frozenset[PrincipalId],
        slots: TaskSlots | None,
    ) -> ApprovalResult:
        if slots is not None:
            slots.release_slot(req.task_id)
        task = asyncio.current_task()
        cancelling = task.cancelling() if task else 0
        deadline = asyncio.get_running_loop().time() + self._timeout
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer:
                result = await adapter.request_approval(
                    context.channel_id, req, eligible=eligible, thread_id=context.thread_id
                )
        except TimeoutError:
            result = ApprovalResult("timeout")
        except Exception:
            logger.exception("承認の要求に失敗しました")
            result = ApprovalResult("denied")
        # Adapter が取り消しを握りつぶして値を返しても、期限とタスクの取り消しは core が守る
        if timer.expired() or asyncio.get_running_loop().time() >= deadline:
            result = ApprovalResult("timeout")
        _raise_if_cancelled(cancelling)
        if slots is not None:
            await slots.reacquire_slot(req.task_id)
            _raise_if_cancelled(cancelling)
        if result.decision == "approved" and result.approver not in eligible:
            logger.warning("資格のない承認を拒否しました: %s", result.approver)
            return ApprovalResult("denied", result.approver)
        if result.decision not in ("approved", "denied", "timeout", "unavailable"):
            return ApprovalResult("denied")
        return result

    def consume(
        self,
        approval_id: str,
        call: ToolCall,
        *,
        context: ToolContext,
        level: Level,
        files: tuple[ApprovalFile, ...] = (),
    ) -> bool:
        """承認を使う。1 回限りで、引数、添付の中身、タスク、依頼者が同じで、レベルが上がって
        いないこと。"""
        grant = self._grants.pop(approval_id, None)
        if grant is None or level > grant.level:
            return False
        current = self.args_hash(
            call, task_id=context.task_id, requester=context.requester, files=files
        )
        return current == grant.args_hash

    def _should_notify(self, req: ApprovalRequest) -> bool:
        """同じ内容の通知と、同じ依頼者からの大量の通知を抑える。"""
        now = self._monotonic()
        self._notified = {k: t for k, t in self._notified.items() if now - t < self._window}
        key = (req.requester, self._audit.hmac_hex(req.call.name + describe_call(req.call)))
        if key in self._notified:
            return False
        if sum(1 for r, _ in self._notified if r == req.requester) >= self._window_max:
            return False
        self._notified[key] = now
        return True

    async def _notify_admins(
        self, adapter: ApprovalChannel, context: ToolContext, req: ApprovalRequest
    ) -> None:
        if not self._should_notify(req):
            return
        head = (
            "承認できる admin がいないため、ツールの実行を拒否しました。\n"
            f"依頼者: {req.requester}\nタスク: {req.task_id}\nツール: {req.call.name}"
        )
        text = f"{head}\n対象: {describe_targets(req.call) or '(本文は省略)'}"
        failed: list[PrincipalId] = []
        admins = sorted(a for a in self._auth.admins() if a.startswith(f"{adapter.platform}:"))
        for admin in admins:
            try:
                sent = await adapter.send_dm(admin, text)
            except Exception:
                logger.exception("DM の送信に失敗しました")
                sent = False
            if not sent:
                failed.append(admin)
        if failed and context.is_dm:
            # 依頼者との DM に書いても admin には届かない
            logger.warning("admin への DM に失敗し、通知できませんでした: %s", ", ".join(failed))
        elif failed:
            # チャンネルにはほかの人もいるので、引数は載せない
            mentions = " ".join(adapter.mention(a) for a in failed)
            try:
                await adapter.send(
                    context.channel_id, f"{mentions}\n{head}", thread_id=context.thread_id
                )
            except Exception:
                logger.exception("admin への通知に失敗しました")
