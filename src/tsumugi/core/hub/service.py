"""HubService: Agent Hub の操作の唯一の入口(docs/AGENT_HUB.md 5 節)。

認可(admin だけ)、承認レベル、承認、監査、本文ログを、ここでまとめて行う。入口(Discord など)は
`SessionManager` を直接使わず、必ずこの層を通す。`SessionManager` はこの層の内側にだけ持つ。

LLM のツール呼び出しからは使えない(`hub.*` はツールとして提供しない)。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from tsumugi.core.approval import ApprovalChannel, ApprovalService, canonical_arguments
from tsumugi.core.audit import AuditLog, split_tool_args
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog, Kind
from tsumugi.core.hub.backend import AgentBackend, BackendError, OutcomeUnknownError
from tsumugi.core.hub.input_check import unsafe_input_reason
from tsumugi.core.hub.repo import (
    HubError,
    HubRepo,
    InvalidStateError,
    SessionClosedError,
    SessionLimitError,
    SessionOfflineError,
    UnknownWorkspaceError,
)
from tsumugi.core.hub.session import HubUpdate, SessionInfo, SessionManager
from tsumugi.core.levels import ToolLevels
from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.types import Level, PrincipalId, ToolCall, ToolContext

logger = logging.getLogger(__name__)

# 最初の版は Claude Code だけ。実際の起動のコマンドはブリッジが固定する
AGENT_LABEL = "既定(最初の版は Claude Code)"
# 指示の長さの上限(ローカルの会話の入力の上限と同じ)
MAX_INSTRUCTION_CHARS = 32_000
_NOTICE = "注意: 開始した後の外部エージェントの操作は、tsumugi の承認の対象外です。\n"

_Arguments = dict[str, Any]
_Build = Callable[[], Awaitable[_Arguments]]


class HubAccessDeniedError(HubError):
    """admin でない、または基盤が一致しないとき。"""


class HubForbiddenError(HubError):
    """レベル表で禁止(L4)されている操作。"""


class HubNotApprovedError(HubError):
    """承認されなかった、または承認が無効になったとき。`decision` に理由を持つ。"""

    def __init__(self, decision: str) -> None:
        self.decision = decision
        super().__init__(f"承認されなかったため、実行しませんでした({decision})")


class InvalidRequestError(HubError):
    """指示が空、または記録できない形のとき。"""


@dataclass(frozen=True)
class HubCaller:
    """操作する人と、操作した場所。"""

    requester: PrincipalId
    platform: str
    channel_id: str
    thread_id: str | None = None
    is_dm: bool = False


@dataclass
class StartSpec:
    """開始の依頼。承認を待つ間に書き換えられた場合は、実行しない。"""

    workspace_key: str
    instruction: str
    backend: str | None = None


def _utcnow() -> datetime:
    return datetime.now(UTC)


class HubService:
    def __init__(
        self,
        *,
        store: Store,
        backends: Mapping[str, AgentBackend],
        default_backend: str,
        workspaces: Iterable[str],
        levels: ToolLevels,
        approvals: ApprovalService,
        audit: AuditLog,
        bodylog: BodyLog,
        authorizer: Authorizer,
        max_sessions: int = 2,
        clock: Callable[[], datetime] = _utcnow,
        call_timeout_sec: float = 30.0,
    ) -> None:
        self._backends = dict(backends)
        self._default_backend = default_backend
        self._workspaces = frozenset(workspaces)
        self._max_sessions = max_sessions
        self._levels = levels
        self._approvals = approvals
        self._audit = audit
        self._bodylog = bodylog
        self._auth = authorizer
        self._repo = HubRepo(store)
        self._clock = clock
        self._manager = SessionManager(
            store,
            self._backends,
            default_backend,
            self._workspaces,
            max_sessions=max_sessions,
            clock=clock,
            call_timeout_sec=call_timeout_sec,
        )
        # 本文ログに書いた後の変化。入口はここから読む
        self.updates: asyncio.Queue[HubUpdate] = asyncio.Queue()
        self._flush_lock = asyncio.Lock()

    # ---- 共通の部品 ----

    async def _record(
        self,
        event: str,
        operation: str,
        caller: HubCaller,
        *,
        status: str,
        task_id: str | None = None,
        level: Level | None = None,
        arguments: _Arguments | None = None,
        reason: str | None = None,
    ) -> None:
        plain, hashed = (
            split_tool_args(ToolCall("hub", operation, arguments))
            if arguments is not None
            else ({}, {})
        )
        if reason is not None:
            plain["reason"] = reason
        await self._audit.record(
            event,
            principal=caller.requester,
            name=self._auth.name_of(caller.requester),
            platform=caller.platform,
            channel_id=caller.channel_id,
            task_id=task_id,
            tool=operation,
            level=level,
            status=status,
            plain=plain,
            hashed=hashed,
        )

    async def _require_admin(
        self, operation: str, caller: HubCaller, adapter: ApprovalChannel | None = None
    ) -> None:
        if (
            self._auth.is_admin(caller.requester)
            and caller.requester.startswith(f"{caller.platform}:")
            and (adapter is None or adapter.platform == caller.platform)
        ):
            return
        await self._record("hub_access_denied", operation, caller, status="denied")
        raise HubAccessDeniedError("この操作は admin だけが使えます")

    async def _session_for(self, operation: str, caller: HubCaller, session_id: str) -> SessionInfo:
        info = await self._manager.get(session_id)
        if info.platform != caller.platform:
            await self._record("hub_access_denied", operation, caller, status="denied")
            raise HubAccessDeniedError("ほかの基盤のセッションは操作できません")
        return info

    @contextlib.asynccontextmanager
    async def _rejections(
        self,
        operation: str,
        caller: HubCaller,
        arguments: _Arguments,
        task_id: str | None = None,
    ) -> AsyncIterator[None]:
        """承認の前に断った操作も監査に残す(`ToolGate` が実行しない呼び出しを残すのと同じ)。"""
        try:
            yield
        except HubAccessDeniedError, HubNotApprovedError:
            raise  # それぞれの場所で記録している
        except HubError as e:
            await self._record(
                _event_of(operation),
                operation,
                caller,
                status="rejected",
                task_id=task_id,
                arguments=arguments,
                reason=type(e).__name__,
            )
            raise

    def _require_configured(self, info: SessionInfo) -> None:
        """開始の後で設定から外した作業場所やバックエンドでは、続きの指示や再開をしない。"""
        if info.workspace_key not in self._workspaces:
            raise UnknownWorkspaceError(f"許可されていない作業場所です: {info.workspace_key}")
        if info.backend not in self._backends:
            raise SessionOfflineError(f"バックエンドが利用できません: {info.backend}")

    async def _write_body(
        self, task_id: str, kind: Kind, content: str, principal: PrincipalId
    ) -> None:
        await self._bodylog.write(task_id, kind, content, principal=principal)

    async def _flush(self) -> None:
        """取り込んだ変化を配り、返事の本文を本文ログに書く。"""
        async with self._flush_lock:
            while not self._manager.updates.empty():
                update = self._manager.updates.get_nowait()
                self.updates.put_nowait(update)
                if update.message is None or update.requester is None:
                    continue
                try:
                    await self._write_body(
                        update.instruction_id or update.session_id,
                        "reply",
                        update.message,
                        update.requester,
                    )
                except Exception as e:
                    # 返事はすでに外部で作られているので、記録に失敗しても届ける
                    logger.warning("返事を本文ログに書けませんでした(%s)", type(e).__name__)

    async def _authorize(
        self,
        operation: str,
        caller: HubCaller,
        adapter: ApprovalChannel,
        task_id: str,
        build: _Build,
    ) -> tuple[_Arguments, Level]:
        """レベルに応じて承認を求め、実行してよい引数を返す。

        `build` は、実行する内容をいまの状態から作る。承認の前と後で 2 回呼び、内容が変わって
        いれば実行しない。
        """
        async with self._rejections(operation, caller, {}, task_id):
            original = await build()
        try:
            canonical = canonical_arguments(original)
        except ValueError as e:
            raise InvalidRequestError(str(e)) from e
        level = self._levels.hub_level(operation)

        async def refuse(decision: str, reason: str) -> HubNotApprovedError:
            await self._record(
                _event_of(operation),
                operation,
                caller,
                status="denied",
                task_id=task_id,
                level=level,
                arguments=original,
                reason=reason,
            )
            return HubNotApprovedError(decision)

        if level >= Level.L4:
            await refuse("forbidden", "禁止されている操作")
            raise HubForbiddenError(f"この操作は禁止されています: {operation}")

        context = ToolContext(
            task_id=task_id,
            requester=caller.requester,
            platform=caller.platform,
            channel_id=caller.channel_id,
            thread_id=caller.thread_id,
            is_dm=caller.is_dm,
        )
        approval_id: str | None = None
        if level >= Level.L2:
            request = self._approvals.build_request(
                ToolCall("hub", operation, copy.deepcopy(original)), level, context
            )
            request = replace(request, summary=_NOTICE + request.summary)
            result = await self._approvals.handle(adapter, context, request)
            if result.decision != "approved":
                raise await refuse(result.decision, "承認されなかった")
            approval_id = request.approval_id

        try:
            current = await build()
            changed = canonical_arguments(current) != canonical
        except Exception:
            await refuse("invalid", "承認の後に実行できなくなった")
            raise
        if changed:
            raise await refuse("invalid", "引数が変更された")
        level_now = self._levels.hub_level(operation)
        if level_now > level:
            raise await refuse("invalid", "レベルが上がった")
        if approval_id is not None and not self._approvals.consume(
            approval_id, ToolCall("hub", operation, current), context=context, level=level_now
        ):
            raise await refuse("invalid", "承認が無効")
        return current, level

    async def _execute(
        self,
        operation: str,
        caller: HubCaller,
        task_id: str,
        level: Level,
        arguments: _Arguments,
        action: Callable[[], Awaitable[SessionInfo]],
    ) -> SessionInfo:
        async def record(status: str, extra: _Arguments | None = None) -> None:
            await self._record(
                _event_of(operation),
                operation,
                caller,
                status=status,
                task_id=task_id,
                level=level,
                arguments={**arguments, **(extra or {})},
            )

        # 記録できなければ、実行しない
        await record("started")
        try:
            info = await action()
        except asyncio.CancelledError:
            await record("cancelled")
            raise
        except OutcomeUnknownError:
            await record("unknown")
            raise
        except Exception:
            await record("failed")
            raise
        else:
            await uncancellable(record("success", {"session_id": info.id}))
            return info
        finally:
            await self._flush()

    # ---- 操作 ----

    async def start(
        self,
        spec: StartSpec,
        caller: HubCaller,
        adapter: ApprovalChannel,
        *,
        create_thread: Callable[[], Awaitable[str]],
    ) -> SessionInfo:
        """承認の後で `create_thread` を呼び、そのスレッドにセッションを開始する。"""
        operation = "hub.start_session"
        await self._require_admin(operation, caller, adapter)

        async def build() -> _Arguments:
            if spec.workspace_key not in self._workspaces:
                raise UnknownWorkspaceError(f"許可されていない作業場所です: {spec.workspace_key}")
            backend = self._default_backend if spec.backend is None else spec.backend
            if backend not in self._backends:
                raise SessionOfflineError(f"バックエンドが利用できません: {backend}")
            _require_text(spec.instruction)
            return {
                "backend": backend,
                "agent": AGENT_LABEL,
                "workspace": spec.workspace_key,
                "instruction": spec.instruction,
            }

        asked = {
            "workspace": spec.workspace_key,
            "backend": self._default_backend if spec.backend is None else spec.backend,
        }
        async with self._rejections(operation, caller, {**asked, "instruction": spec.instruction}):
            first = await build()
            # 上限に達していれば、承認を求める前に断る(確定の判定は SessionManager が行う)
            if len(await self._manager.list_open()) >= self._max_sessions:
                raise SessionLimitError(
                    f"同時に開けるセッションの上限({self._max_sessions} 件)に達しています"
                )
        task_id = uuid.uuid4().hex
        await self._write_body(task_id, "prompt", first["instruction"], caller.requester)
        arguments, level = await self._authorize(operation, caller, adapter, task_id, build)

        async def action() -> SessionInfo:
            thread_id = await create_thread()
            # 開始に失敗してもスレッドは残るので、先に Hub のスレッドとして記録する
            await uncancellable(
                self._repo.add_thread(
                    caller.platform, thread_id, self._clock().astimezone(UTC).isoformat()
                )
            )
            return await self._manager.start(
                platform=caller.platform,
                thread_id=thread_id,
                workspace_key=arguments["workspace"],
                instruction=arguments["instruction"],
                backend=arguments["backend"],
                request_id=task_id,
                requester=caller.requester,
                instruction_id=task_id,
            )

        return await self._execute(operation, caller, task_id, level, arguments, action)

    async def resume(
        self, session_id: str, caller: HubCaller, adapter: ApprovalChannel
    ) -> SessionInfo:
        operation = "hub.resume_session"
        await self._require_admin(operation, caller, adapter)

        async def build() -> _Arguments:
            info = await self._session_for(operation, caller, session_id)
            if not info.is_open:
                raise SessionClosedError(f"セッションは既に閉じられています: {session_id}")
            self._require_configured(info)
            if info.external_id is None or info.state not in ("stopped", "failed"):
                raise InvalidStateError(
                    f"stopped または failed のセッションだけ再開できます: state={info.state}"
                )
            return {
                "backend": info.backend,
                "agent": AGENT_LABEL,
                "workspace": info.workspace_key,
                "session_id": info.id,
                "external_id": info.external_id,
                "thread_id": info.thread_id,
            }

        task_id = uuid.uuid4().hex
        arguments, level = await self._authorize(operation, caller, adapter, task_id, build)

        async def action() -> SessionInfo:
            return await self._manager.resume(
                session_id,
                request_id=task_id,
                expected_external_id=arguments["external_id"],
                requester=caller.requester,
                instruction_id=task_id,
            )

        return await self._execute(operation, caller, task_id, level, arguments, action)

    async def send(
        self,
        session_id: str,
        text: str,
        caller: HubCaller,
        adapter: ApprovalChannel,
        *,
        notify: Callable[[], Awaitable[object]] | None = None,
    ) -> SessionInfo:
        """指示を送る。`notify` は受け付けたことの表示で、失敗したら実行しない。"""
        operation = "hub.send"
        await self._require_admin(operation, caller, adapter)

        async def build() -> _Arguments:
            info = await self._session_for(operation, caller, session_id)
            self._require_configured(info)
            _require_text(text)
            return {
                "backend": info.backend,
                "workspace": info.workspace_key,
                "session_id": info.id,
                "instruction": text,
            }

        async with self._rejections(operation, caller, {"session_id": session_id}):
            first = await build()
        task_id = uuid.uuid4().hex
        await self._write_body(task_id, "prompt", first["instruction"], caller.requester)
        arguments, level = await self._authorize(operation, caller, adapter, task_id, build)
        if level == Level.L1:
            # 通知できない場合は実行しない
            try:
                if notify is None:
                    await adapter.send(
                        caller.channel_id,
                        f"Hub の操作を実行します: {operation}",
                        thread_id=caller.thread_id,
                    )
                else:
                    await notify()
            except Exception:
                await self._record(
                    _event_of(operation),
                    operation,
                    caller,
                    status="not_executed",
                    task_id=task_id,
                    level=level,
                    arguments=arguments,
                    reason="実行の通知に失敗",
                )
                raise

        async def action() -> SessionInfo:
            return await self._manager.send(
                session_id,
                arguments["instruction"],
                request_id=task_id,
                requester=caller.requester,
                instruction_id=task_id,
            )

        return await self._execute(operation, caller, task_id, level, arguments, action)

    async def stop(
        self, session_id: str, caller: HubCaller, adapter: ApprovalChannel
    ) -> SessionInfo:
        return await self._end("hub.stop", session_id, caller, adapter, self._manager.stop)

    async def close(
        self, session_id: str, caller: HubCaller, adapter: ApprovalChannel
    ) -> SessionInfo:
        return await self._end("hub.close", session_id, caller, adapter, self._manager.close)

    async def abandon(
        self, session_id: str, caller: HubCaller, adapter: ApprovalChannel
    ) -> tuple[SessionInfo, bool]:
        """`close` を試し、外部を止められないときだけ、Hub 側の枠を空ける。

        2 番目の値が True なら、外部を止めていない(動き続けているかもしれない)。
        """
        try:
            return await self.close(session_id, caller, adapter), False
        except (SessionOfflineError, BackendError) as e:
            operation = "hub.close"
            info = await self._session_for(operation, caller, session_id)
            # 記録できなければ、閉じない
            await self._record(
                _event_of(operation),
                operation,
                caller,
                status="abandoned",
                task_id=uuid.uuid4().hex,
                level=self._levels.hub_level(operation),
                arguments={
                    "backend": info.backend,
                    "workspace": info.workspace_key,
                    "session_id": info.id,
                },
                reason=f"外部を止めずに閉じた({type(e).__name__})",
            )
            return await self._manager.abandon(session_id), True

    async def _end(
        self,
        operation: str,
        session_id: str,
        caller: HubCaller,
        adapter: ApprovalChannel,
        method: Callable[[str], Awaitable[SessionInfo]],
    ) -> SessionInfo:
        """止める側の操作。通知の失敗では妨げないので、通知は入口が結果を表示して行う。"""
        await self._require_admin(operation, caller, adapter)

        async def build() -> _Arguments:
            info = await self._session_for(operation, caller, session_id)
            return {
                "backend": info.backend,
                "workspace": info.workspace_key,
                "session_id": info.id,
            }

        task_id = uuid.uuid4().hex
        arguments, level = await self._authorize(operation, caller, adapter, task_id, build)

        async def action() -> SessionInfo:
            return await method(session_id)

        return await self._execute(operation, caller, task_id, level, arguments, action)

    # ---- 参照 ----

    async def _require_read(self, caller: HubCaller) -> None:
        await self._require_admin("hub.read", caller)
        # 読み取りには承認の画面がないので、L2 以上にされたら断る
        if self._levels.hub_level("hub.read") >= Level.L2:
            await self._record("hub_access_denied", "hub.read", caller, status="denied")
            raise HubForbiddenError("この操作は禁止されています: hub.read")

    async def get(self, session_id: str, caller: HubCaller) -> SessionInfo:
        await self._require_read(caller)
        return await self._session_for("hub.read", caller, session_id)

    async def find_by_thread(self, thread_id: str, caller: HubCaller) -> SessionInfo | None:
        await self._require_read(caller)
        return await self._manager.find_by_thread(caller.platform, thread_id)

    async def list_open(self, caller: HubCaller) -> list[SessionInfo]:
        await self._require_read(caller)
        return [s for s in await self._manager.list_open() if s.platform == caller.platform]

    async def check_admin(
        self, operation: str, caller: HubCaller, adapter: ApprovalChannel
    ) -> None:
        """入口が、操作の前に admin かを確かめる(拒否は監査に残る)。"""
        await self._require_admin(operation, caller, adapter)

    # ---- 投稿先を決めるための参照(利用者の操作ではない。結果を利用者に返さないこと) ----

    async def is_hub_thread(self, platform: str, thread_id: str) -> bool:
        return await self._repo.is_hub_thread(platform, thread_id)

    async def thread_session(self, platform: str, thread_id: str) -> SessionInfo | None:
        return await self._manager.find_by_thread(platform, thread_id)

    async def session_for_delivery(self, session_id: str) -> SessionInfo:
        return await self._manager.get(session_id)

    async def sessions_for_delivery(self) -> list[SessionInfo]:
        return await self._manager.list_open()

    def workspace_configured(self, workspace_key: str) -> bool:
        return workspace_key in self._workspaces

    # ---- 起動時と定期の突き合わせ(外部の状態を読むだけ) ----

    async def recover(self) -> None:
        try:
            await self._manager.recover()
        finally:
            await self._flush()

    async def poll_once(self, *, interval_sec: float = 5.0, max_backoff_sec: float = 300.0) -> None:
        try:
            await self._manager.poll_once(
                interval_sec=interval_sec, max_backoff_sec=max_backoff_sec
            )
        finally:
            await self._flush()

    async def run(self, interval_sec: float = 5.0, max_backoff_sec: float = 300.0) -> None:
        """`poll_once` を繰り返す(取り消しで終わる)。"""
        while True:
            try:
                await self.poll_once(interval_sec=interval_sec, max_backoff_sec=max_backoff_sec)
            except Exception as e:
                logger.warning("ポーリング周期の実行に失敗しました(%s)", type(e).__name__)
            await asyncio.sleep(interval_sec)


def _require_text(text: str) -> None:
    if not text.strip():
        raise InvalidRequestError("指示が空です")
    if len(text) > MAX_INSTRUCTION_CHARS:
        raise InvalidRequestError(f"指示は {MAX_INSTRUCTION_CHARS} 文字までです")
    if (reason := unsafe_input_reason(text)) is not None:
        raise InvalidRequestError(reason)


def _event_of(operation: str) -> str:
    if operation in ("hub.start_session", "hub.resume_session"):
        return "hub_session_started"
    if operation == "hub.send":
        return "hub_instruction"
    return "hub_session_stopped"


__all__ = [
    "AGENT_LABEL",
    "MAX_INSTRUCTION_CHARS",
    "HubAccessDeniedError",
    "HubCaller",
    "HubForbiddenError",
    "HubNotApprovedError",
    "HubService",
    "InvalidRequestError",
    "StartSpec",
]
