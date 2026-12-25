from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CHANNEL, DAVE
from tsumugi.core.audit import AuditLog
from tsumugi.core.queue import Job, QueueClosedError, QueueFullError, TaskQueue
from tsumugi.core.store import Store
from tsumugi.core.types import InboundMessage


def message(principal: str = BOB, text: str = "x") -> InboundMessage:
    return InboundMessage("discord", principal, CHANNEL, None, "m", text)


class Runner:
    """各タスクは、`finish` で終わらせるまで走り続ける。"""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.events: dict[str, asyncio.Event] = {}

    async def __call__(self, job: Job) -> None:
        self.started.append(job.msg.text)
        await self.events.setdefault(job.msg.text, asyncio.Event()).wait()

    def finish(self, text: str) -> None:
        self.events.setdefault(text, asyncio.Event()).set()


@pytest.fixture
async def make_queue(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    store = await Store.open(tmp_path / "q.db")
    queues: list[TaskQueue] = []

    def factory(**options: Any) -> TaskQueue:
        options.setdefault("max_pending_per_user", 10)
        queue = TaskQueue(
            store,
            AuditLog(store, instance="t", hmac_key=b"k" * 32),
            is_admin={ALICE}.__contains__,
            **options,
        )
        queues.append(queue)
        return queue

    yield factory
    for queue in queues:
        await queue.stop()
    await store.close()


async def settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0.001)


async def test_order_and_concurrency(make_queue: Callable[..., TaskQueue]) -> None:
    queue, runner = make_queue(max_concurrent=2), Runner()
    queue.start(runner)
    for name in "abcd":
        await queue.submit(message(text=name), "fast")
    await settle()
    assert runner.started == ["a", "b"]
    assert queue.waiting_ahead() == 2
    runner.finish("b")
    await settle()
    assert runner.started == ["a", "b", "c"]
    for name in "acd":
        runner.finish(name)
    async with asyncio.timeout(5):
        await queue.join()
    assert queue.waiting_ahead() is None


async def test_slot_release_and_resume_order(make_queue: Callable[..., TaskQueue]) -> None:
    queue, runner = make_queue(), Runner()
    queue.start(runner)
    a = await queue.submit(message(text="a"), "fast")
    b = await queue.submit(message(text="b"), "fast")
    await queue.submit(message(text="c"), "fast")
    await queue.submit(message(text="d"), "fast")
    await settle()
    queue.release_slot(a.id)  # a は承認待ち
    queue.release_slot(a.id)  # 二重に呼んでも同じ
    await settle()
    assert runner.started == ["a", "b"]
    assert a.status == "awaiting_approval"
    queue.release_slot(b.id)
    await settle()
    first = asyncio.create_task(queue.reacquire_slot(a.id))
    second = asyncio.create_task(queue.reacquire_slot(b.id))
    await settle()
    assert not first.done()
    runner.finish("c")
    await settle()
    assert first.done()
    assert not second.done()
    assert runner.started == ["a", "b", "c"]  # d より先に、再開する
    runner.finish("a")
    await settle()
    assert second.done()
    await queue.reacquire_slot(b.id)  # 持っていれば何もしない
    await queue.reacquire_slot("none")
    queue.release_slot("none")


async def test_cancel_while_waiting_to_resume(make_queue: Callable[..., TaskQueue]) -> None:
    queue = make_queue()
    release = asyncio.Event()

    async def runner(job: Job) -> None:
        if job.msg.text == "a":
            queue.release_slot(job.id)
            await release.wait()
            await queue.reacquire_slot(job.id)
            raise AssertionError("取り消したのに再開した")
        await asyncio.Event().wait()

    queue.start(runner)
    a = await queue.submit(message(text="a"), "fast")
    await queue.submit(message(text="b"), "fast")
    await settle()
    release.set()
    await settle()
    assert await queue.cancel(a.id, BOB) == "ok"
    assert await queue.cancel(a.id, BOB) in ("wrong_state", "not_found")
    await settle()
    assert [j.msg.text for j in queue.list_jobs()] == ["b"]


async def test_limits_timeout_and_failure(make_queue: Callable[..., TaskQueue]) -> None:
    queue = make_queue(max_pending_per_user=1, task_timeout_sec=0.05)
    finished: list[tuple[str, str, bool]] = []

    async def on_finished(job: Job) -> None:
        finished.append((job.msg.text, job.status, job.timed_out))
        raise RuntimeError("通知の失敗は、無視する")

    async def runner(job: Job) -> None:
        if job.msg.text == "error":
            raise ValueError("boom")
        if job.msg.text == "own-timeout":
            raise TimeoutError
        await asyncio.sleep(10)

    queue.on_finished = on_finished
    queue.start(runner)
    await queue.submit(message(text="slow"), "fast")
    with pytest.raises(QueueFullError):
        await queue.submit(message(), "fast")
    await queue.submit(message(DAVE, "error"), "fast")
    async with asyncio.timeout(5):
        await queue.join()
    await queue.submit(message(text="own-timeout"), "fast")
    async with asyncio.timeout(5):
        await queue.join()
    assert sorted(finished, key=lambda f: ["slow", "error", "own-timeout"].index(f[0])) == [
        ("slow", "failed", True),
        ("error", "failed", False),
        ("own-timeout", "failed", False),
    ]


async def test_ack_failure_and_cancel_during_ack(make_queue: Callable[..., TaskQueue]) -> None:
    queue, runner = make_queue(), Runner()
    queue.start(runner)

    async def fail(job: Job) -> None:
        raise OSError("送れない")

    async def cancel(job: Job) -> None:
        assert await queue.cancel(job.id, BOB) == "ok"

    with pytest.raises(OSError, match="送れない"):
        await queue.submit(message(), "fast", ack=fail)
    job = await queue.submit(message(), "fast", ack=cancel)
    await settle()
    assert job.status == "cancelled"
    assert runner.started == []
    assert queue.list_jobs() == []


async def test_defer_kill_permissions_and_stop(
    make_queue: Callable[..., TaskQueue],
) -> None:
    queue, runner = make_queue(), Runner()
    queue.start(runner)
    a = await queue.submit(message(text="a"), "fast")
    b = await queue.submit(message(text="b"), "fast")
    assert await queue.defer(a.id, BOB) == "wrong_state"
    assert await queue.defer(b.id, DAVE) == "forbidden"
    with pytest.raises(PermissionError):
        await queue.kill_running(BOB)
    await settle()
    assert queue.get(a.id) is a
    await queue.stop()
    assert a.status == "interrupted"
    assert b.status == "queued"  # 次回の起動で復元する
    with pytest.raises(QueueClosedError):
        await queue.submit(message(), "fast")

    restored, again = make_queue(), Runner()
    assert await restored.recover(lambda msg: True) == []
    assert [j.id for j in restored.list_jobs()] == [b.id]
    restored.start(again)
    await settle()
    assert again.started == ["b"]
