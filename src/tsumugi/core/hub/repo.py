"""Agent Hub のセッションと出来事の永続化(docs/AGENT_HUB.md 3 節)。

tsumugi.db には状態と識別子だけを保存し、指示・返事・プロンプトの本文は保存しない。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

import aiosqlite

from tsumugi.core.hub.backend import BackendEvent, PendingPrompt, WorkState
from tsumugi.core.store.db import Store


class HubError(Exception):
    """Agent Hub の操作の失敗を表す基底例外。"""


class SessionLimitError(HubError):
    """同時に開けるセッションの上限に達しているとき。"""


class SessionNotFoundError(HubError):
    """指定したセッションが存在しないとき。"""


class ThreadInUseError(HubError):
    """指定したスレッドに既にセッションがあるとき。"""


class UnknownWorkspaceError(HubError):
    """許可されていない作業場所のキーが指定されたとき。"""


class SessionClosedError(HubError):
    """既に閉じられたセッションに対して操作しようとしたとき。"""


class SessionOfflineError(HubError):
    """バックエンドやブリッジと切断されており操作できないとき。"""


class InvalidStateError(HubError):
    """セッションの現在の状態では実行できない操作が呼ばれたとき。"""


@dataclass(frozen=True)
class SessionRow:
    """`hub_sessions` テーブルの 1 行。"""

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
    created_at: str
    updated_at: str
    requester: str | None
    instruction_id: str | None


def resolve_work_state(
    stored_state: WorkState,
    *,
    stop_requested: bool,
    reported_state: WorkState,
) -> WorkState:
    """保存済みの状態と外部の報告から、次に保存する作業状態を決める純粋関数。

    - `stop_requested` で保存が既に `'stopped'`(停止を確認済み)なら、後から届いた出来事が
      何であっても `'stopped'` のままにする(`resume` するまで)。
    - `stop_requested` のとき、外部が `'failed'` か `'stopped'` なら `'stopped'` にする。
    """
    if stop_requested and (stored_state == "stopped" or reported_state in ("failed", "stopped")):
        return "stopped"
    return reported_state


def _row_to_session(row: aiosqlite.Row) -> SessionRow:
    return SessionRow(
        id=str(row["id"]),
        platform=str(row["platform"]),
        thread_id=str(row["thread_id"]),
        backend=str(row["backend"]),
        external_id=None if row["external_id"] is None else str(row["external_id"]),
        workspace_key=str(row["workspace_key"]),
        state=cast(WorkState, str(row["state"])),
        is_open=bool(row["is_open"]),
        stop_requested=bool(row["stop_requested"]),
        cursor=None if row["cursor"] is None else str(row["cursor"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        requester=None if row["requester"] is None else str(row["requester"]),
        instruction_id=None if row["instruction_id"] is None else str(row["instruction_id"]),
    )


async def _fetch_session(conn: aiosqlite.Connection, session_id: str) -> SessionRow:
    async with conn.execute("SELECT * FROM hub_sessions WHERE id = ?", (session_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise SessionNotFoundError(f"セッションが見つかりません: {session_id}")
    return _row_to_session(row)


async def _insert_state_event(
    conn: aiosqlite.Connection,
    *,
    session_id: str,
    external_id: str | None,
    state: WorkState,
    now: str,
    prompt: PendingPrompt | None = None,
) -> None:
    prompt_id = prompt.prompt_id if prompt is not None else None
    prompt_kind = prompt.kind if prompt is not None else None
    await conn.execute(
        "INSERT INTO hub_events"
        " (session_id, external_id, cursor, state, prompt_id, prompt_kind, created_at)"
        " VALUES (?, ?, NULL, ?, ?, ?, ?)",
        (session_id, external_id, state, prompt_id, prompt_kind, now),
    )


PolledStatusKind = Literal["none", "new_cursor", "state_only"]


class HubRepo:
    """`hub_sessions` と `hub_events` への読み書き。"""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def get_session(self, session_id: str) -> SessionRow | None:
        row = await self._store.fetchone("SELECT * FROM hub_sessions WHERE id = ?", (session_id,))
        return None if row is None else _row_to_session(row)

    async def find_by_thread(self, platform: str, thread_id: str) -> SessionRow | None:
        row = await self._store.fetchone(
            "SELECT * FROM hub_sessions WHERE platform = ? AND thread_id = ?",
            (platform, thread_id),
        )
        return None if row is None else _row_to_session(row)

    async def list_open(self) -> list[SessionRow]:
        rows = await self._store.fetchall(
            "SELECT * FROM hub_sessions WHERE is_open = 1 ORDER BY created_at, id"
        )
        return [_row_to_session(r) for r in rows]

    async def create_session(
        self,
        *,
        session_id: str,
        platform: str,
        thread_id: str,
        backend: str,
        workspace_key: str,
        max_sessions: int,
        now: str,
        requester: str | None = None,
        instruction_id: str | None = None,
    ) -> SessionRow:
        """上限とスレッドの重複を検査し、`starting` の行を 1 つのトランザクションで作成する。"""
        async with self._store.transaction() as conn:
            async with conn.execute("SELECT COUNT(*) FROM hub_sessions WHERE is_open = 1") as cur:
                count_row = await cur.fetchone()
            assert count_row is not None
            if int(count_row[0]) >= max_sessions:
                raise SessionLimitError(
                    f"同時に開けるセッションの上限({max_sessions} 件)に達しています"
                )
            async with conn.execute(
                "SELECT 1 FROM hub_sessions WHERE platform = ? AND thread_id = ?",
                (platform, thread_id),
            ) as cur:
                if await cur.fetchone() is not None:
                    raise ThreadInUseError(
                        f"このスレッドには既にセッションがあります: {platform}:{thread_id}"
                    )
            await conn.execute(
                "INSERT INTO hub_sessions (id, platform, thread_id, backend, external_id,"
                " workspace_key, state, is_open, stop_requested, cursor, created_at, updated_at,"
                " requester, instruction_id)"
                " VALUES (?, ?, ?, ?, NULL, ?, 'starting', 1, 0, NULL, ?, ?, ?, ?)",
                (
                    session_id,
                    platform,
                    thread_id,
                    backend,
                    workspace_key,
                    now,
                    now,
                    requester,
                    instruction_id,
                ),
            )
            await _insert_state_event(
                conn,
                session_id=session_id,
                external_id=None,
                state="starting",
                now=now,
            )
            return await _fetch_session(conn, session_id)

    async def add_thread(self, platform: str, thread_id: str, now: str) -> None:
        async with self._store.transaction() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO hub_threads (platform, thread_id, created_at)"
                " VALUES (?, ?, ?)",
                (platform, thread_id, now),
            )

    async def is_hub_thread(self, platform: str, thread_id: str) -> bool:
        row = await self._store.fetchone(
            "SELECT 1 FROM hub_threads WHERE platform = ? AND thread_id = ?"
            " UNION SELECT 1 FROM hub_sessions WHERE platform = ? AND thread_id = ?",
            (platform, thread_id, platform, thread_id),
        )
        return row is not None

    async def delete_session(self, session_id: str) -> None:
        async with self._store.transaction() as conn:
            await conn.execute("DELETE FROM hub_sessions WHERE id = ?", (session_id,))

    async def set_external_id(self, session_id: str, external_id: str, now: str) -> SessionRow:
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE hub_sessions SET external_id = ?, updated_at = ? WHERE id = ?",
                (external_id, now, session_id),
            )
            return await _fetch_session(conn, session_id)

    async def update_state(self, session_id: str, state: WorkState, now: str) -> SessionRow:
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            if current.state == state:
                return current
            await conn.execute(
                "UPDATE hub_sessions SET state = ?, updated_at = ? WHERE id = ?",
                (state, now, session_id),
            )
            await _insert_state_event(
                conn,
                session_id=session_id,
                external_id=current.external_id,
                state=state,
                now=now,
            )
            return await _fetch_session(conn, session_id)

    async def set_instruction(
        self, session_id: str, requester: str | None, instruction_id: str | None
    ) -> None:
        """直近の指示の ID と指示した人を記録する。渡されなければ変えない。"""
        if instruction_id is None:
            return
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE hub_sessions SET requester = ?, instruction_id = ? WHERE id = ?",
                (requester, instruction_id, session_id),
            )

    async def mark_running(self, session_id: str, now: str) -> SessionRow:
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            if current.state == "running" and not current.stop_requested:
                return current
            await conn.execute(
                "UPDATE hub_sessions SET state = 'running', stop_requested = 0, updated_at = ?"
                " WHERE id = ?",
                (now, session_id),
            )
            if current.state != "running":
                await _insert_state_event(
                    conn,
                    session_id=session_id,
                    external_id=current.external_id,
                    state="running",
                    now=now,
                )
            return await _fetch_session(conn, session_id)

    async def set_stop_requested(
        self, session_id: str, stop_requested: bool, now: str
    ) -> SessionRow:
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE hub_sessions SET stop_requested = ?, updated_at = ? WHERE id = ?",
                (int(stop_requested), now, session_id),
            )
            return await _fetch_session(conn, session_id)

    async def mark_resumed(self, session_id: str, external_id: str, now: str) -> SessionRow:
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            await conn.execute(
                "UPDATE hub_sessions SET external_id = ?, cursor = NULL, stop_requested = 0,"
                " state = 'starting', updated_at = ? WHERE id = ?",
                (external_id, now, session_id),
            )
            if current.state != "starting":
                await _insert_state_event(
                    conn,
                    session_id=session_id,
                    external_id=external_id,
                    state="starting",
                    now=now,
                )
            return await _fetch_session(conn, session_id)

    async def close_session(self, session_id: str, now: str) -> SessionRow:
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE hub_sessions SET is_open = 0, updated_at = ? WHERE id = ?",
                (now, session_id),
            )
            return await _fetch_session(conn, session_id)

    async def mark_all_open_unknown(self, now: str) -> list[SessionRow]:
        async with self._store.transaction() as conn:
            async with conn.execute(
                "SELECT * FROM hub_sessions WHERE is_open = 1 ORDER BY created_at, id"
            ) as cur:
                before_rows = [_row_to_session(r) for r in await cur.fetchall()]
            changed = False
            for row in before_rows:
                if row.state != "unknown":
                    changed = True
                    await _insert_state_event(
                        conn,
                        session_id=row.id,
                        external_id=row.external_id,
                        state="unknown",
                        now=now,
                    )
            if changed:
                await conn.execute(
                    "UPDATE hub_sessions SET state = 'unknown', updated_at = ?"
                    " WHERE is_open = 1 AND state != 'unknown'",
                    (now,),
                )
            async with conn.execute(
                "SELECT * FROM hub_sessions WHERE is_open = 1 ORDER BY created_at, id"
            ) as cur:
                rows = await cur.fetchall()
            return [_row_to_session(r) for r in rows]

    async def record_cursor_event(
        self,
        session_id: str,
        external_id: str,
        event: BackendEvent,
        now: str,
    ) -> tuple[SessionRow, bool]:
        """cursor 付きの出来事を 1 つのトランザクションで保存する。

        新規に入ったときだけ `hub_sessions` の `state` と `cursor` を更新して `(row, True)` を返す。
        """
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            next_state = resolve_work_state(
                current.state,
                stop_requested=current.stop_requested,
                reported_state=event.state,
            )
            prompt_id = event.prompt.prompt_id if event.prompt is not None else None
            prompt_kind = event.prompt.kind if event.prompt is not None else None
            cur = await conn.execute(
                "INSERT OR IGNORE INTO hub_events"
                " (session_id, external_id, cursor, state, prompt_id, prompt_kind, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    external_id,
                    event.cursor,
                    next_state,
                    prompt_id,
                    prompt_kind,
                    now,
                ),
            )
            if cur.rowcount != 1:
                return current, False
            await conn.execute(
                "UPDATE hub_sessions SET state = ?, cursor = ?, updated_at = ? WHERE id = ?",
                (next_state, event.cursor, now, session_id),
            )
            return await _fetch_session(conn, session_id), True

    async def record_state_change(
        self,
        session_id: str,
        external_id: str,
        reported_state: WorkState,
        prompt: PendingPrompt | None,
        now: str,
        *,
        force_stopped: bool = False,
    ) -> tuple[SessionRow, bool]:
        """status 確認や外部消失による状態の変化だけを保存する(cursor は進めない)。"""
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            next_state: WorkState = (
                "stopped"
                if force_stopped
                else resolve_work_state(
                    current.state,
                    stop_requested=current.stop_requested,
                    reported_state=reported_state,
                )
            )
            if next_state == current.state:
                return current, False
            await _insert_state_event(
                conn,
                session_id=session_id,
                external_id=external_id,
                state=next_state,
                now=now,
                prompt=prompt,
            )
            await conn.execute(
                "UPDATE hub_sessions SET state = ?, updated_at = ? WHERE id = ?",
                (next_state, now, session_id),
            )
            return await _fetch_session(conn, session_id), True

    async def record_polled_status(
        self,
        session_id: str,
        external_id: str,
        event: BackendEvent,
        now: str,
    ) -> tuple[SessionRow, PolledStatusKind]:
        """event_stream が無いバックエンドの status 結果を 1 つのトランザクションで保存する。"""
        async with self._store.transaction() as conn:
            current = await _fetch_session(conn, session_id)
            next_state = resolve_work_state(
                current.state,
                stop_requested=current.stop_requested,
                reported_state=event.state,
            )
            prompt_id = event.prompt.prompt_id if event.prompt is not None else None
            prompt_kind = event.prompt.kind if event.prompt is not None else None
            cur = await conn.execute(
                "INSERT OR IGNORE INTO hub_events"
                " (session_id, external_id, cursor, state, prompt_id, prompt_kind, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    external_id,
                    event.cursor,
                    next_state,
                    prompt_id,
                    prompt_kind,
                    now,
                ),
            )
            if cur.rowcount == 1:
                await conn.execute(
                    "UPDATE hub_sessions SET state = ?, cursor = ?, updated_at = ? WHERE id = ?",
                    (next_state, event.cursor, now, session_id),
                )
                return await _fetch_session(conn, session_id), "new_cursor"
            if next_state != current.state:
                await _insert_state_event(
                    conn,
                    session_id=session_id,
                    external_id=external_id,
                    state=next_state,
                    now=now,
                    prompt=event.prompt,
                )
                await conn.execute(
                    "UPDATE hub_sessions SET state = ?, updated_at = ? WHERE id = ?",
                    (next_state, now, session_id),
                )
                return await _fetch_session(conn, session_id), "state_only"
            return current, "none"
