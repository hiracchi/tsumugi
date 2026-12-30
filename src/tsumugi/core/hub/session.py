"""SessionManager: 外部エージェントのセッション管理と状態の突き合わせ(docs/AGENT_HUB.md 3 節)。

core 層のため、チャット基盤・承認・監査ログ・本文ログには依存しない。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from tsumugi.core.hub.backend import (
    AgentBackend,
    BackendError,
    BackendEvent,
    BackendOfflineError,
    Capabilities,
    OutcomeUnknownError,
    PendingPrompt,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
    WorkState,
)
from tsumugi.core.hub.repo import (
    HubError,
    HubRepo,
    InvalidStateError,
    SessionClosedError,
    SessionLimitError,
    SessionNotFoundError,
    SessionOfflineError,
    SessionRow,
    ThreadInUseError,
    UnknownWorkspaceError,
    resolve_work_state,
)
from tsumugi.core.store.db import Store, uncancellable

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SessionInfo:
    """公開するセッションの状態。`online` はメモリ上の接続状態で DB には保存しない。"""

    id: str
    platform: str
    thread_id: str
    backend: str
    external_id: str | None
    workspace_key: str
    state: WorkState
    is_open: bool
    stop_requested: bool
    cursor: str | None
    online: bool


@dataclass(frozen=True)
class HubUpdate:
    """外部から取り込んだ変化の通知。DB commit 後にメモリ上のキューへ積む。"""

    session_id: str
    state: WorkState
    message: str | None = None
    prompt: PendingPrompt | None = None
    # 取り込んだ時点の、直近の指示の ID と指示した人(本文ログの紐付け用)
    instruction_id: str | None = None
    requester: str | None = None
    note: Literal["rejected"] | None = None


@dataclass
class _OfflineState:
    failures: int
    failed_at: datetime


class SessionManager:
    """外部エージェントのセッションの状態遷移・永続化・ポーリングを管理する。"""

    def __init__(
        self,
        store: Store,
        backends: Mapping[str, AgentBackend],
        default_backend: str,
        workspaces: Iterable[str],
        max_sessions: int = 2,
        clock: Callable[[], datetime] = _utcnow,
        call_timeout_sec: float = 30.0,
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions は 1 以上にしてください")
        if call_timeout_sec <= 0:
            raise ValueError("call_timeout_sec は正の数にしてください")
        self._repo = HubRepo(store)
        self._backends = backends
        self._default_backend = default_backend
        self._workspaces = frozenset(workspaces)
        self._max_sessions = max_sessions
        self._clock = clock
        self._call_timeout_sec = call_timeout_sec
        self.updates: asyncio.Queue[HubUpdate] = asyncio.Queue()
        self._locks: dict[str, asyncio.Lock] = {}
        self._offline: dict[str, _OfflineState] = {}

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat(timespec="microseconds")

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def _is_online(self, row: SessionRow) -> bool:
        return row.backend in self._backends and row.id not in self._offline

    def _to_info(self, row: SessionRow) -> SessionInfo:
        return SessionInfo(
            id=row.id,
            platform=row.platform,
            thread_id=row.thread_id,
            backend=row.backend,
            external_id=row.external_id,
            workspace_key=row.workspace_key,
            state=row.state,
            is_open=row.is_open,
            stop_requested=row.stop_requested,
            cursor=row.cursor,
            online=self._is_online(row),
        )

    def _record_offline_failure(self, session_id: str) -> None:
        prev = self._offline.get(session_id)
        failures = 1 if prev is None else prev.failures + 1
        self._offline[session_id] = _OfflineState(failures=failures, failed_at=self._clock())

    def _mark_online(self, session_id: str) -> None:
        self._offline.pop(session_id, None)

    def _log_error(self, op: str, session_id: str, exc: BaseException) -> None:
        # 例外メッセージに本文が含まれうるため、例外の型名だけを記録する
        logger.warning(
            "セッション %s の %s に失敗しました(%s)",
            session_id,
            op,
            type(exc).__name__,
        )

    async def _require_session(self, session_id: str) -> SessionRow:
        row = await self._repo.get_session(session_id)
        if row is None:
            raise SessionNotFoundError(f"セッションが見つかりません: {session_id}")
        return row

    async def _require_capabilities(self, row: SessionRow) -> tuple[AgentBackend, Capabilities]:
        backend_obj = self._backends.get(row.backend)
        if backend_obj is None:
            self._record_offline_failure(row.id)
            raise SessionOfflineError(f"バックエンドが利用できません: {row.backend}")
        try:
            async with asyncio.timeout(self._call_timeout_sec):
                caps = await backend_obj.capabilities()
        except Exception as e:
            self._log_error("capabilities", row.id, e)
            self._record_offline_failure(row.id)
            raise SessionOfflineError(f"バックエンドに接続できません({type(e).__name__})") from e
        return backend_obj, caps

    # ---- 参照 ----

    async def get(self, session_id: str) -> SessionInfo:
        row = await self._require_session(session_id)
        return self._to_info(row)

    async def find_by_thread(self, platform: str, thread_id: str) -> SessionInfo | None:
        row = await self._repo.find_by_thread(platform, thread_id)
        return None if row is None else self._to_info(row)

    async def list_open(self) -> list[SessionInfo]:
        rows = await self._repo.list_open()
        return [self._to_info(r) for r in rows]

    # ---- 操作 ----

    async def start(
        self,
        *,
        platform: str,
        thread_id: str,
        workspace_key: str,
        instruction: str,
        request_id: str,
        backend: str | None = None,
        requester: str | None = None,
        instruction_id: str | None = None,
    ) -> SessionInfo:
        if workspace_key not in self._workspaces:
            raise UnknownWorkspaceError(f"許可されていない作業場所です: {workspace_key}")
        backend_name = self._default_backend if backend is None else backend
        backend_obj = self._backends.get(backend_name)
        if backend_obj is None:
            raise SessionOfflineError(f"バックエンドが利用できません: {backend_name}")

        session_id = uuid.uuid4().hex
        async with self._lock_for(session_id):
            try:
                await self._repo.create_session(
                    session_id=session_id,
                    platform=platform,
                    thread_id=thread_id,
                    backend=backend_name,
                    workspace_key=workspace_key,
                    max_sessions=self._max_sessions,
                    now=self._now(),
                    requester=requester,
                    instruction_id=instruction_id,
                )
            except asyncio.CancelledError:
                await uncancellable(self._repo.delete_session(session_id))
                self._locks.pop(session_id, None)
                raise
            except BaseException:
                self._locks.pop(session_id, None)
                raise

            try:
                async with asyncio.timeout(self._call_timeout_sec):
                    ref = await backend_obj.start(
                        workspace_key=workspace_key,
                        agent=None,
                        instruction=instruction,
                        request_id=request_id,
                    )
            except OutcomeUnknownError, asyncio.CancelledError:
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise
            except BackendError:
                await uncancellable(self._repo.delete_session(session_id))
                self._locks.pop(session_id, None)
                raise
            except Exception as e:
                self._log_error("start", session_id, e)
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise OutcomeUnknownError(
                    f"セッション開始の結果が不明です({type(e).__name__})"
                ) from e

            row = await uncancellable(
                self._repo.set_external_id(session_id, ref.external_id, self._now())
            )
            self._mark_online(session_id)
            return self._to_info(row)

    async def send(
        self,
        session_id: str,
        text: str,
        *,
        request_id: str,
        requester: str | None = None,
        instruction_id: str | None = None,
    ) -> SessionInfo:
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            if not row.is_open:
                raise SessionClosedError(f"セッションは既に閉じられています: {session_id}")
            row = await self._refresh_locked(row)
            if not self._is_online(row):
                raise SessionOfflineError(f"セッションは切断中です: {session_id}")
            if row.external_id is None or row.state != "idle":
                raise InvalidStateError(f"idle のときだけ指示を送れます: state={row.state}")
            backend_obj = self._backends[row.backend]
            ref = SessionRef(row.backend, row.external_id)
            try:
                async with asyncio.timeout(self._call_timeout_sec):
                    await backend_obj.send(ref, text, request_id=request_id)
            except OutcomeUnknownError, asyncio.CancelledError:
                await uncancellable(
                    self._repo.set_instruction(session_id, requester, instruction_id)
                )
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise
            except BackendOfflineError:
                self._record_offline_failure(session_id)
                raise
            except BackendError:
                raise
            except Exception as e:
                self._log_error("send", session_id, e)
                await uncancellable(
                    self._repo.set_instruction(session_id, requester, instruction_id)
                )
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise OutcomeUnknownError(f"指示の送信結果が不明です({type(e).__name__})") from e

            await uncancellable(self._repo.set_instruction(session_id, requester, instruction_id))
            updated = await uncancellable(self._repo.mark_running(session_id, self._now()))
            self._mark_online(session_id)
            return self._to_info(updated)

    async def _stop_locked(self, row: SessionRow) -> SessionRow:
        if row.external_id is None:
            raise InvalidStateError("外部セッションがまだ確定していません")
        backend_obj, caps = await self._require_capabilities(row)
        if not caps.stop:
            raise UnsupportedOperationError("このバックエンドは stop に対応していません")
        prev_stop_requested = row.stop_requested
        ref = SessionRef(row.backend, row.external_id)
        await uncancellable(self._repo.set_stop_requested(row.id, True, self._now()))
        try:
            async with asyncio.timeout(self._call_timeout_sec):
                await backend_obj.stop(ref)
        except UnknownSessionError:
            updated = await uncancellable(self._repo.update_state(row.id, "stopped", self._now()))
            self._mark_online(row.id)
            return updated
        except OutcomeUnknownError:
            raise
        except BackendError as e:
            if isinstance(e, BackendOfflineError):
                self._record_offline_failure(row.id)
            await uncancellable(
                self._repo.set_stop_requested(row.id, prev_stop_requested, self._now())
            )
            raise
        except Exception as e:
            self._log_error("stop", row.id, e)
            raise OutcomeUnknownError(f"セッション停止の結果が不明です({type(e).__name__})") from e

        updated = await uncancellable(self._repo.update_state(row.id, "stopped", self._now()))
        self._mark_online(row.id)
        return updated

    async def stop(self, session_id: str) -> SessionInfo:
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            if not row.is_open:
                raise SessionClosedError(f"セッションは既に閉じられています: {session_id}")
            updated = await self._stop_locked(row)
            return self._to_info(updated)

    async def resume(
        self,
        session_id: str,
        *,
        request_id: str,
        expected_external_id: str | None = None,
        requester: str | None = None,
        instruction_id: str | None = None,
    ) -> SessionInfo:
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            if not row.is_open:
                raise SessionClosedError(f"セッションは既に閉じられています: {session_id}")
            if row.external_id is None or row.state not in ("stopped", "failed"):
                raise InvalidStateError(
                    f"stopped または failed のセッションだけ再開できます: state={row.state}"
                )
            if expected_external_id is not None and row.external_id != expected_external_id:
                raise InvalidStateError("承認した時点から、外部のセッションが変わっています")
            backend_obj, caps = await self._require_capabilities(row)
            if not caps.resume:
                raise UnsupportedOperationError("このバックエンドは resume に対応していません")
            ref = SessionRef(row.backend, row.external_id)
            try:
                async with asyncio.timeout(self._call_timeout_sec):
                    new_ref = await backend_obj.resume(ref, request_id=request_id)
            except OutcomeUnknownError, asyncio.CancelledError:
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise
            except BackendOfflineError:
                self._record_offline_failure(session_id)
                raise
            except BackendError:
                raise
            except Exception as e:
                self._log_error("resume", session_id, e)
                await uncancellable(self._repo.update_state(session_id, "unknown", self._now()))
                raise OutcomeUnknownError(
                    f"セッション再開の結果が不明です({type(e).__name__})"
                ) from e

            await uncancellable(self._repo.set_instruction(session_id, requester, instruction_id))
            updated = await uncancellable(
                self._repo.mark_resumed(session_id, new_ref.external_id, self._now())
            )
            self._mark_online(session_id)
            return self._to_info(updated)

    async def close(self, session_id: str) -> SessionInfo:
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            if not row.is_open:
                return self._to_info(row)
            if row.external_id is not None and row.state != "stopped":
                row = await self._stop_locked(row)
            closed = await uncancellable(self._repo.close_session(session_id, self._now()))
            return self._to_info(closed)

    async def abandon(self, session_id: str) -> SessionInfo:
        """外部を止めずに、Hub 側のセッションだけを閉じる(外部は動き続けうる)。"""
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            if not row.is_open:
                return self._to_info(row)
            closed = await uncancellable(self._repo.close_session(session_id, self._now()))
            return self._to_info(closed)

    # ---- 出来事の取り込みとポーリング ----

    async def _read_events(
        self,
        backend_obj: AgentBackend,
        ref: SessionRef,
        after: str | None,
    ) -> list[BackendEvent]:
        try:
            async with asyncio.timeout(self._call_timeout_sec):
                return [ev async for ev in backend_obj.events(ref, after=after)]
        except UnknownSessionError, BackendOfflineError:
            raise
        except BackendError:
            if after is None:
                raise
            async with asyncio.timeout(self._call_timeout_sec):
                return [ev async for ev in backend_obj.events(ref, after=None)]

    async def _ingest_cursor_event(
        self,
        session_id: str,
        external_id: str,
        ev: BackendEvent,
    ) -> SessionRow:
        async def write_and_enqueue() -> SessionRow:
            updated, inserted = await self._repo.record_cursor_event(
                session_id, external_id, ev, self._now()
            )
            if inserted:
                self.updates.put_nowait(
                    HubUpdate(
                        session_id=session_id,
                        state=updated.state,
                        message=ev.message,
                        prompt=ev.prompt,
                        instruction_id=updated.instruction_id,
                        requester=updated.requester,
                        note=ev.note if updated.state == ev.state else None,
                    )
                )
            return updated

        return await uncancellable(write_and_enqueue())

    async def _ingest_state_change(
        self,
        session_id: str,
        external_id: str,
        reported_state: WorkState,
        prompt: PendingPrompt | None,
        *,
        force_stopped: bool = False,
    ) -> SessionRow:
        async def write_and_enqueue() -> SessionRow:
            updated, changed = await self._repo.record_state_change(
                session_id,
                external_id,
                reported_state,
                prompt,
                self._now(),
                force_stopped=force_stopped,
            )
            if changed:
                self.updates.put_nowait(
                    HubUpdate(
                        session_id=session_id,
                        state=updated.state,
                        message=None,
                        prompt=prompt,
                        instruction_id=updated.instruction_id,
                        requester=updated.requester,
                    )
                )
            return updated

        return await uncancellable(write_and_enqueue())

    async def _ingest_polled_status(
        self,
        session_id: str,
        external_id: str,
        st: BackendEvent,
    ) -> SessionRow:
        async def write_and_enqueue() -> SessionRow:
            updated, kind = await self._repo.record_polled_status(
                session_id, external_id, st, self._now()
            )
            if kind == "new_cursor":
                self.updates.put_nowait(
                    HubUpdate(
                        session_id=session_id,
                        state=updated.state,
                        message=st.message,
                        prompt=st.prompt,
                        instruction_id=updated.instruction_id,
                        requester=updated.requester,
                        note=st.note if updated.state == st.state else None,
                    )
                )
            elif kind == "state_only":
                self.updates.put_nowait(
                    HubUpdate(
                        session_id=session_id,
                        state=updated.state,
                        message=None,
                        prompt=st.prompt,
                        instruction_id=updated.instruction_id,
                        requester=updated.requester,
                    )
                )
            return updated

        return await uncancellable(write_and_enqueue())

    async def _refresh_locked(self, row: SessionRow) -> SessionRow:
        if not row.is_open or row.external_id is None:
            return row
        backend_obj = self._backends.get(row.backend)
        if backend_obj is None:
            self._record_offline_failure(row.id)
            return row
        external_id = row.external_id
        ref = SessionRef(row.backend, external_id)
        try:
            async with asyncio.timeout(self._call_timeout_sec):
                caps = await backend_obj.capabilities()
            events_list: list[BackendEvent] = []
            if caps.event_stream:
                events_list = await self._read_events(backend_obj, ref, row.cursor)
        except UnknownSessionError:
            updated = await self._ingest_state_change(
                row.id, external_id, "stopped", None, force_stopped=True
            )
            self._mark_online(row.id)
            return updated
        except Exception as e:
            self._log_error("refresh", row.id, e)
            self._record_offline_failure(row.id)
            return row

        for ev in events_list:
            row = await self._ingest_cursor_event(row.id, external_id, ev)

        try:
            async with asyncio.timeout(self._call_timeout_sec):
                st = await backend_obj.status(ref)
        except UnknownSessionError:
            updated = await self._ingest_state_change(
                row.id, external_id, "stopped", None, force_stopped=True
            )
            self._mark_online(row.id)
            return updated
        except Exception as e:
            self._log_error("refresh", row.id, e)
            self._record_offline_failure(row.id)
            return row

        if caps.event_stream:
            row = await self._ingest_state_change(row.id, external_id, st.state, st.prompt)
        else:
            row = await self._ingest_polled_status(row.id, external_id, st)

        self._mark_online(row.id)
        return row

    async def refresh(self, session_id: str) -> SessionInfo:
        async with self._lock_for(session_id):
            row = await self._require_session(session_id)
            updated = await self._refresh_locked(row)
            return self._to_info(updated)

    async def recover(self) -> None:
        """起動時に open の全セッションをいったん `unknown` にしてから順に突き合わせる。"""
        open_rows = await uncancellable(self._repo.mark_all_open_unknown(self._now()))
        for row in open_rows:
            if row.external_id is None:
                continue
            try:
                await self.refresh(row.id)
            except Exception as e:
                self._log_error("recover", row.id, e)

    async def poll_once(
        self,
        *,
        interval_sec: float = 5.0,
        max_backoff_sec: float = 300.0,
    ) -> None:
        """稼働中の open セッションを 1 巡更新する。offline は指数バックオフで間引く。"""
        open_rows = await self._repo.list_open()
        for row in open_rows:
            if row.external_id is None or row.state in ("stopped", "failed"):
                continue
            offline = self._offline.get(row.id)
            if offline is not None:
                delay = min(interval_sec * (2 ** (offline.failures - 1)), max_backoff_sec)
                if (self._clock() - offline.failed_at).total_seconds() < delay:
                    continue
            try:
                await self.refresh(row.id)
            except Exception as e:
                self._log_error("poll_once", row.id, e)

    async def run(
        self,
        interval_sec: float = 5.0,
        max_backoff_sec: float = 300.0,
    ) -> None:
        """`poll_once` を `interval_sec` ごとに繰り返す(取り消しで終わる)。"""
        while True:
            try:
                await self.poll_once(interval_sec=interval_sec, max_backoff_sec=max_backoff_sec)
            except Exception as e:
                logger.warning("ポーリング周期の実行に失敗しました(%s)", type(e).__name__)
            await asyncio.sleep(interval_sec)


__all__ = [
    "HubError",
    "HubUpdate",
    "InvalidStateError",
    "SessionClosedError",
    "SessionInfo",
    "SessionLimitError",
    "SessionManager",
    "SessionNotFoundError",
    "SessionOfflineError",
    "ThreadInUseError",
    "UnknownWorkspaceError",
    "resolve_work_state",
]
