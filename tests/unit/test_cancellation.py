"""取り消しのタイミングによって、記録が欠けないこと(M1 (1) からの残り)。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, Env
from tests.fakes.adapter import PendingApproval
from tsumugi.core.store.db import uncancellable
from tsumugi.core.types import ToolCall, ToolResult

_TERMINAL = {"forbidden", "denied", "timeout", "unavailable", "cancelled", "success", "failed"}


async def _records(env: Env, task_id: str) -> tuple[list[str], list[str], list[Any]]:
    tool = await env.store.fetchall(
        "SELECT status FROM audit_events WHERE event = 'tool_call' AND task_id = ? ORDER BY id",
        (task_id,),
    )
    approvals = await env.store.fetchall(
        "SELECT event FROM audit_events WHERE event LIKE 'approval_%' AND task_id = ? ORDER BY id",
        (task_id,),
    )
    rows = await env.store.fetchall("SELECT decision FROM approvals WHERE task_id = ?", (task_id,))
    return (
        [r["status"] for r in tool],
        [r["event"] for r in approvals],
        [r["decision"] for r in rows],
    )


async def test_cancel_at_any_point_keeps_records_complete(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env()
    (env.paths.workspace(BOB) / "a").write_text("x")

    async def approve(pending: PendingApproval) -> None:
        pending.click(ALICE)

    env.adapter.on_request = approve
    completed = 0
    for steps in range(400):
        context = env.context(BOB, task_id=f"t{steps}")
        task = asyncio.create_task(
            env.gate.run(
                env.call("filesystem.edit_file", path="a", edits=[]),
                context,
                env.adapter,
                env.executor,
            )
        )
        for _ in range(steps):
            if task.done():
                break
            await asyncio.sleep(0.0002)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            completed += 1
        tool, approvals, decisions = await _records(env, context.task_id)
        if not tool:  # 何も始まる前の取り消し
            assert not approvals
            continue
        # 呼び出しの記録は、必ず終わりの状態で閉じ、終わりは 1 回だけ
        assert tool[-1] in _TERMINAL, (steps, tool)
        assert len([s for s in tool if s in _TERMINAL]) == 1, (steps, tool)
        assert None not in decisions, (steps, tool, approvals)
        if decisions:
            assert [e for e in approvals if e != "approval_requested"], (steps, approvals)
        if completed > 3:
            break
    assert completed
    assert await env.audit.verify()


async def test_swallowed_cancel_during_execution_is_still_cancelled(env: Env) -> None:
    started = asyncio.Event()

    async def swallow(call: ToolCall) -> ToolResult:
        started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(10)
        return ToolResult("握りつぶした")

    task = asyncio.create_task(
        env.gate.run(env.call("sysinfo.get_status"), env.context(BOB), env.adapter, swallow)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await _records(env, "t1"))[0][-1] == "success"  # 実行した事実は残す


async def test_tool_not_offered_is_refused(env: Env) -> None:
    outcome = await env.gate.run(
        env.call("sysinfo.get_status"),
        env.context(BOB),
        env.adapter,
        env.executor,
        available=frozenset(),
    )
    assert outcome.status == "forbidden"
    assert env.executor.calls == []


async def test_uncancellable_finishes_then_raises(caplog: pytest.LogCaptureFixture) -> None:
    done: list[str] = []

    async def work(fail: bool) -> str:
        await asyncio.sleep(0.02)
        if fail:
            raise OSError("書けない")
        done.append("x")
        return "ok"

    assert await uncancellable(work(False)) == "ok"
    for fail in (False, True):
        task = asyncio.create_task(uncancellable(work(fail)))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert done == ["x", "x"]
    assert "取り消し中の操作が失敗しました" in caplog.text


@pytest.mark.parametrize("kind", ["text", "attachment"])
async def test_bodylog_write_survives_cancel(env: Env, kind: str) -> None:
    async def write() -> None:
        if kind == "text":
            await env.bodylog.write("c", "reply", "本文", principal=BOB)
        else:
            await env.bodylog.write_attachment("c", "a.txt", b"x", principal=BOB)

    task = asyncio.create_task(write())
    await asyncio.sleep(0)  # 書き込みを始めたところで取り消す
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    records = await env.bodylog.read("c", viewer=ALICE)
    assert len(records) == 1
    assert kind == "text" or (records[0].blob_path is not None and records[0].blob_path.is_file())
