"""TaskQueue: 永続化するタスクキュー(docs/DESIGN.md 2.5 節)。

- 同時に実行するのは `max_concurrent` 件まで。承認待ちのタスクはスロットを手放し(`TaskSlots`)、
  承認の結果が出たら、待機列の先頭でスロットを待つ。
- 状態は `tasks` テーブルに残す。再起動後は、待機中だけを復元し、実行中と承認待ちは
  `interrupted` にする。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal

from tsumugi.core.audit import AuditLog, mask_secrets
from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.types import InboundMessage, MessageRef, PrincipalId

logger = logging.getLogger(__name__)

TaskStatus = Literal[
    "queued",
    "running",
    "awaiting_approval",
    "done",
    "failed",
    "cancelled",
    "killed",
    "interrupted",
]
Outcome = Literal["ok", "not_found", "forbidden", "wrong_state"]


class QueueFullError(Exception):
    """ユーザーごとの上限を超える。"""


class QueueClosedError(Exception):
    """停止中なので受け付けない。"""


@dataclass(eq=False)
class Job:
    id: str
    msg: InboundMessage
    preset: str
    position: int
    status: TaskStatus = "queued"
    ack: MessageRef | None = None
    started_at: str | None = None
    # 取り消しを指示した理由。指示されたら、回答を送らない
    stop_reason: Literal["cancelled", "killed", "interrupted"] | None = None
    stopped_by: PrincipalId | None = None
    timed_out: bool = False
    delivered: bool = False  # 回答を送った(以後の中断の表示で、上書きしない)
    task: asyncio.Task[None] | None = None
    waiter: asyncio.Future[None] | None = None  # 承認後にスロットを待っている


Runner = Callable[[Job], Awaitable[None]]
FinishedHook = Callable[[Job], Awaitable[None]]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _storable(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def _payload(msg: InboundMessage) -> str:
    return _storable(
        json.dumps(
            {
                "text": msg.text,
                "command": msg.command,
                "message_id": msg.message_id,
                "guild_id": msg.guild_id,
                "is_dm": msg.is_dm,
                "attachments": len(msg.attachments),
            },
            ensure_ascii=False,
        )
    )


class TaskQueue:
    def __init__(
        self,
        store: Store,
        audit: AuditLog,
        *,
        max_concurrent: int = 1,
        max_pending_per_user: int = 3,
        task_timeout_sec: float = 1800,
        is_admin: Callable[[PrincipalId], bool],
        on_finished: FinishedHook | None = None,
    ) -> None:
        self._store = store
        self._audit = audit
        self._max_concurrent = max_concurrent
        self._max_per_user = max_pending_per_user
        self._timeout = task_timeout_sec
        self._is_admin = is_admin
        self.on_finished = on_finished
        self._runner: Runner | None = None
        self._closed = False
        self._position = 0
        self._jobs: dict[str, Job] = {}  # 終わっていないタスク
        self._waiting: list[str] = []  # 待機列(先頭から実行する)
        self._holding: set[str] = set()  # スロットを持つタスク
        self._background: set[asyncio.Task[Any]] = set()
        self._idle = asyncio.Event()
        self._idle.set()

    # ---- 参照 ----

    def get(self, task_id: str) -> Job | None:
        return self._jobs.get(task_id)

    def list_jobs(self) -> list[Job]:
        """実行中、承認待ち、待機中(待機列の順)のタスク。"""
        order = {task_id: i for i, task_id in enumerate(self._waiting)}
        ranks = {"running": 0, "awaiting_approval": 1, "queued": 2}
        return sorted(
            self._jobs.values(),
            key=lambda j: (ranks.get(j.status, 3), order.get(j.id, len(order)), j.position),
        )

    def waiting_ahead(self) -> int | None:
        """次に投入するタスクがすぐ実行できるなら None、そうでなければ先に待っている件数。"""
        if len(self._holding) < self._max_concurrent and not self._waiting:
            return None
        return len(self._waiting)

    async def join(self) -> None:
        """終わっていないタスクと、後処理がなくなるまで待つ(主にテスト用)。"""
        while self._jobs or self._background:
            self._idle.clear()
            if self._background:
                await asyncio.wait(set(self._background))
            elif self._jobs:
                await self._idle.wait()

    # ---- 投入と操作 ----

    async def submit(
        self,
        msg: InboundMessage,
        preset: str,
        *,
        ack: Callable[[Job], Awaitable[MessageRef | None]] | None = None,
    ) -> Job:
        """タスクを登録する。`ack`(受付の応答)が終わってから、実行の対象にする。"""
        if self._closed:
            raise QueueClosedError("停止中です")
        if sum(j.msg.principal == msg.principal for j in self._jobs.values()) >= self._max_per_user:
            raise QueueFullError(f"同時に持てるタスクは {self._max_per_user} 件までです")
        self._position += 1
        job = Job(uuid.uuid4().hex[:12], msg, preset, self._position)
        self._jobs[job.id] = job  # await より前に数える
        try:
            await uncancellable(self._insert(job))
            await self._audit.record(
                "task_submitted",
                principal=msg.principal,
                platform=msg.platform,
                channel_id=msg.channel_id,
                task_id=job.id,
                status="queued",
                plain={"preset": preset},
                hashed={"text": msg.text},
            )
            if ack is not None:
                job.ack = await ack(job)
                await self._persist(job)
        except BaseException:
            if self._jobs.pop(job.id, None) is not None:
                job.status = "failed"
                await uncancellable(self._persist(job, finished=True))
            raise
        if job.id in self._jobs:  # 受付の応答中に取り消された場合は、ここで入れない
            self._waiting.append(job.id)
            self._dispatch()
        return job

    def _allowed(self, job: Job, by: PrincipalId) -> bool:
        return job.msg.principal == by or self._is_admin(by)

    async def _deny(self, job: Job, by: PrincipalId, action: str) -> Outcome:
        await self._audit.record(
            "access_denied",
            principal=by,
            task_id=job.id,
            status="denied",
            plain={"reason": "他人のタスク", "command": action},
        )
        return "forbidden"

    async def cancel(self, task_id: str, by: PrincipalId) -> Outcome:
        """待機中・承認待ちのタスクを取り消す(自分のものだけ。admin は全員分)。"""
        job = self._jobs.get(task_id)
        if job is None:
            return "not_found"
        if not self._allowed(job, by):
            return await self._deny(job, by, "cancel")
        if job.status not in ("queued", "awaiting_approval") or job.stop_reason is not None:
            return "wrong_state"
        job.stop_reason, job.stopped_by = "cancelled", by
        if job.task is None:
            await self._finish(job, "cancelled")
        else:
            job.task.cancel()
        return "ok"

    async def defer(self, task_id: str, by: PrincipalId) -> Outcome:
        """待機中のタスクを、待機列の末尾へ移す。"""
        job = self._jobs.get(task_id)
        if job is None:
            return "not_found"
        if not self._allowed(job, by):
            return await self._deny(job, by, "defer")
        if job.status != "queued" or job.id not in self._waiting:
            return "wrong_state"
        self._waiting.remove(job.id)
        self._waiting.append(job.id)
        self._position += 1
        job.position = self._position
        await self._persist(job)
        return "ok"

    async def kill_running(self, by: PrincipalId) -> list[str]:
        """実行中のタスクをすべて強制終了する(admin だけ)。終了させた ID を返す。"""
        if not self._is_admin(by):
            raise PermissionError("kill は admin だけが使えます")
        killed: list[str] = []
        for job in list(self._jobs.values()):
            running = job.status == "running" and job.task is not None and not job.task.done()
            if running and job.task is not None and job.stop_reason is None:
                job.stop_reason, job.stopped_by = "killed", by
                job.task.cancel()
                killed.append(job.id)
        return killed

    # ---- TaskSlots(承認待ち) ----

    def release_slot(self, task_id: str) -> None:
        job = self._jobs.get(task_id)
        if job is None or task_id not in self._holding:
            return
        self._holding.discard(task_id)
        job.status = "awaiting_approval"
        self._spawn(self._persist(job))
        self._dispatch()

    async def reacquire_slot(self, task_id: str) -> None:
        job = self._jobs.get(task_id)
        if job is None or task_id in self._holding:
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        job.waiter = waiter
        # 待機列の先頭へ(先に再開を待っているタスクの後ろ)
        index = 0
        while index < len(self._waiting) and self._jobs[self._waiting[index]].waiter is not None:
            index += 1
        self._waiting.insert(index, task_id)
        self._dispatch()
        try:
            await waiter
        finally:
            job.waiter = None
            if task_id in self._waiting:
                self._waiting.remove(task_id)

    # ---- 実行 ----

    def start(self, runner: Runner) -> None:
        self._runner = runner
        self._dispatch()

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._background.add(task)

        def done(t: asyncio.Task[None]) -> None:
            self._background.discard(t)
            if not t.cancelled() and (error := t.exception()) is not None:
                logger.error("キューの後処理に失敗しました", exc_info=error)

        task.add_done_callback(done)

    def _dispatch(self) -> None:
        while (
            self._runner is not None
            and not self._closed
            and self._waiting
            and len(self._holding) < self._max_concurrent
        ):
            job = self._jobs[self._waiting.pop(0)]
            if job.waiter is not None:
                if job.waiter.done():  # 取り消されたが、まだ後始末をしていない
                    continue
                self._holding.add(job.id)
                job.status = "running"
                job.waiter.set_result(None)
            else:
                self._holding.add(job.id)
                job.status = "running"
                job.started_at = _now()
                job.task = asyncio.create_task(self._run(job, self._runner))
                job.task.add_done_callback(partial(self._completed, job))
            self._spawn(self._persist(job))

    async def _run(self, job: Job, runner: Runner) -> None:
        timer = asyncio.timeout(self._timeout)
        try:
            async with timer:
                await runner(job)
        finally:
            job.timed_out = timer.expired()

    def _completed(self, job: Job, task: asyncio.Task[None]) -> None:
        error = None if task.cancelled() else task.exception()
        if error is not None and not job.timed_out:
            logger.error("タスク %s が失敗しました", job.id, exc_info=error)
        status: TaskStatus
        if job.stop_reason is not None:
            status = job.stop_reason
        elif task.cancelled():
            status = "interrupted"
        elif job.timed_out or error is not None:
            status = "failed"
        else:
            status = "done"
        self._spawn(self._finish(job, status))

    async def _finish(self, job: Job, status: TaskStatus) -> None:
        if self._jobs.get(job.id) is not job:
            return
        del self._jobs[job.id]
        self._holding.discard(job.id)
        if job.id in self._waiting:
            self._waiting.remove(job.id)
        job.status = status
        self._dispatch()
        self._idle.set()

        async def record() -> None:
            await self._persist(job, finished=True)
            if status in ("cancelled", "killed", "interrupted") or job.timed_out:
                await self._record_stop(job, "timeout" if job.timed_out else status)

        await uncancellable(record())
        if self.on_finished is not None:
            try:
                await self.on_finished(job)
            except Exception:
                logger.exception("タスクの終了の通知に失敗しました")

    async def _record_stop(self, job: Job, status: str) -> None:
        plain = {"by": job.stopped_by} if job.stopped_by else {}
        await self._audit.record(
            "task_cancelled",
            principal=job.msg.principal,
            platform=job.msg.platform,
            channel_id=job.msg.channel_id,
            task_id=job.id,
            status=status,
            plain=plain,
        )

    # ---- 永続化 ----

    async def _insert(self, job: Job) -> None:
        msg = job.msg
        async with self._store.transaction() as conn:
            await conn.execute(
                "INSERT INTO tasks (id, principal, platform, channel_id, thread_id, preset,"
                " status, created_at, position, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job.id,
                    msg.principal,
                    msg.platform,
                    msg.channel_id,
                    msg.thread_id,
                    job.preset,
                    job.status,
                    _now(),
                    job.position,
                    _payload(msg),
                ),
            )

    async def _persist(
        self, job: Job, *, finished: bool = False, keep_payload: str | None = None
    ) -> None:
        """今の状態を書く。値はトランザクションの中で読むので、順序が前後しても最新になる。"""
        async with self._store.transaction() as conn:
            await conn.execute(
                "UPDATE tasks SET status = ?, started_at = ?, position = ?, ack_message_id = ?"
                " WHERE id = ?",
                (
                    job.status,
                    job.started_at,
                    job.position,
                    job.ack.message_id if job.ack else None,
                    job.id,
                ),
            )
            if finished:
                await conn.execute(
                    "UPDATE tasks SET finished_at = ?, payload = ? WHERE id = ?",
                    (_now(), keep_payload, job.id),
                )

    async def recover(self, allow: Callable[[InboundMessage], bool]) -> list[Job]:
        """前回の終わっていないタスクを復元する。`start` の前に 1 回だけ呼ぶ。

        待機中は、今の設定でも許可される(`allow`)ものだけを待機列に戻す。添付は取り直せないので、
        添付のあるタスクは、実行中・承認待ちと同じく `interrupted` にする。

        中断を依頼者に知らせる必要のあるタスクを返す(再投入を促す)。前回の起動で知らせる前に
        止まった分も含む。知らせたら `mark_notified` を呼ぶ。
        """
        # interrupted で payload が残っているのは、まだ知らせていないもの
        rows = await self._store.fetchall(
            "SELECT * FROM tasks WHERE status IN ('queued', 'running', 'awaiting_approval')"
            " OR (status = 'interrupted' AND payload IS NOT NULL) ORDER BY position"
        )
        row = await self._store.fetchone("SELECT MAX(position) AS p FROM tasks")
        self._position = int(row["p"] or 0) if row is not None else 0
        interrupted: list[Job] = []
        for r in rows:
            payload = json.loads(r["payload"] or "{}")
            msg = InboundMessage(
                r["platform"],
                r["principal"],
                r["channel_id"],
                r["thread_id"],
                payload.get("message_id", ""),
                payload.get("text", ""),
                command=payload.get("command"),
                guild_id=payload.get("guild_id"),
                is_dm=bool(payload.get("is_dm")),
            )
            job = Job(r["id"], msg, r["preset"], r["position"])
            if r["ack_message_id"]:
                job.ack = MessageRef(
                    msg.platform, msg.channel_id, r["ack_message_id"], msg.thread_id
                )
            status: TaskStatus | None = None
            if r["status"] == "interrupted":
                job.status = "interrupted"
                interrupted.append(job)
                continue
            if r["status"] != "queued" or payload.get("attachments") or not r["payload"]:
                status = "interrupted"
                interrupted.append(job)
            elif not allow(msg):
                status = "cancelled"
                logger.warning(
                    "復元するタスクの依頼者が許可されていません: %s", mask_secrets(msg.principal)
                )
            if status is None:
                self._jobs[job.id] = job
                self._waiting.append(job.id)
            else:
                job.status = status
                await uncancellable(self._close_recovered(job))
        return interrupted

    async def _close_recovered(self, job: Job) -> None:
        """復元しないタスクを終了にする。中断を知らせるものは、宛先の情報だけを残す。"""
        notice = None
        if job.status == "interrupted":
            notice = json.dumps({"guild_id": job.msg.guild_id, "is_dm": job.msg.is_dm})
        await self._persist(job, finished=True, keep_payload=notice)
        await self._record_stop(job, job.status)

    async def mark_notified(self, task_id: str) -> None:
        """中断を知らせたので、次の起動では知らせない。"""

        async def clear() -> None:
            async with self._store.transaction() as conn:
                await conn.execute("UPDATE tasks SET payload = NULL WHERE id = ?", (task_id,))

        await uncancellable(clear())

    async def stop(self) -> None:
        """受け付けを止め、実行中と承認待ちを中断する。待機中は、DB に残して次回復元する。"""
        self._closed = True
        running = []
        for job in list(self._jobs.values()):
            if job.task is not None:
                if job.stop_reason is None:
                    job.stop_reason = "interrupted"
                job.task.cancel()
                running.append(job.task)
        if running:
            await asyncio.wait(running)
        while self._background:
            await asyncio.wait(set(self._background))
        self._jobs.clear()
        self._waiting.clear()
        self._holding.clear()
        self._idle.set()
