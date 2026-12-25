"""ToolGate のテスト。実行は記録するだけの Executor で、ツールは実際には動かない。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CAROL, STRANGER, Env
from tests.fakes.adapter import PendingApproval
from tsumugi.core.levels import LevelDecision
from tsumugi.core.types import Level, ToolCall


def dangerous(env: Env) -> list[tuple[ToolCall, str]]:
    """承認なしで実行されてはいけない呼び出しと、その承認者(4.7 節)。"""
    workspace = env.paths.workspace(BOB)
    (workspace / "exists").write_text("old")
    (workspace / "src").write_text("x")
    return [
        (env.call("filesystem.edit_file", path="exists", edits=[]), ALICE),
        (env.call("filesystem.write_file", path="exists", content="new"), ALICE),
        (env.call("filesystem.move_file", source="src", destination="exists"), ALICE),
        (env.call("code-interpreter.run", code="print(1)"), BOB),
        (env.call("memory.delete_entities", entityNames=["a"]), BOB),
        (env.call("fetch.fetch", url="https://example.com/?d=secret"), ALICE),
    ]


async def test_dangerous_tools_do_not_run_without_an_answer(
    make_env: Callable[..., Any],
) -> None:
    env: Env = await make_env(timeout_sec=0.02)
    for call, _ in dangerous(env):
        assert (await env.run(call)).status == "timeout", call.name
    assert env.executor.calls == []


async def test_dangerous_tools_do_not_run_when_denied(env: Env) -> None:
    for call, approver in dangerous(env):
        env.auto_click(approver, approve=False)
        assert (await env.run(call)).status == "denied", call.name
    assert env.executor.calls == []


@pytest.mark.parametrize(
    "name",
    ["ssh.exec", "shell.exec", "filesystem.read_media_file", "sftp.delete"],
)
async def test_forbidden_is_never_executed(env: Env, name: str) -> None:
    outcome = await env.run(env.call(name, command="ls"), ALICE)
    assert (outcome.status, outcome.level) == ("forbidden", Level.L4)
    assert outcome.result.is_error
    assert env.executor.calls == []
    assert env.adapter.requests == []
    assert ("tool_call", "forbidden") in await env.events()


async def test_unknown_requester_cannot_run_even_l0(env: Env) -> None:
    outcome = await env.run(env.call("sysinfo.get_status"), STRANGER)
    assert outcome.status == "forbidden"
    assert env.executor.calls == []


async def test_non_json_arguments_are_forbidden(env: Env) -> None:
    outcome = await env.run(env.call("sysinfo.get_status", x=b"1"))
    assert outcome.status == "forbidden"


async def test_l0_runs_silently(env: Env) -> None:
    outcome = await env.run(env.call("sysinfo.get_status"))
    assert outcome.status == "executed"
    assert env.adapter.sent == []
    assert env.adapter.requests == []
    assert await env.events() == [
        ("tool_call", "resolved"),
        ("tool_call", "started"),
        ("tool_call", "success"),
    ]


async def test_l1_notifies_and_runs(env: Env) -> None:
    outcome = await env.run(env.call("filesystem.write_file", path="new", content="本文"))
    assert outcome.status == "executed"
    [(_, text)] = env.adapter.sent
    assert "filesystem.write_file" in text
    assert "本文" not in text
    path = str(env.paths.workspace(BOB) / "new")
    assert env.executor.calls[0].arguments["path"] == path
    rows = await env.store.fetchall("SELECT detail_json FROM audit_events")
    assert all("本文" not in r["detail_json"] for r in rows)
    assert all(path in r["detail_json"] for r in rows)
    bodies = await env.bodylog.read("t1", viewer=ALICE)
    assert [b.kind for b in bodies] == ["tool_args", "tool_result"]
    assert "本文" in (bodies[0].content or "")


async def test_l1_does_not_run_if_notice_fails(env: Env) -> None:
    env.adapter.send_error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await env.run(env.call("duckduckgo.search", query="q"))
    assert env.executor.calls == []


async def test_approved_l3_runs_once(env: Env) -> None:
    env.auto_click(CAROL)
    call = dangerous(env)[0][0]
    assert (await env.run(call, BOB)).status == "executed"
    assert len(env.executor.calls) == 1
    # 承認は使い回せない: 同じ呼び出しでも、もう一度承認が必要
    env.auto_click(CAROL, approve=False)
    assert (await env.run(call, BOB)).status == "denied"
    assert len(env.executor.calls) == 1


async def test_arguments_changed_after_approval(env: Env) -> None:
    call = env.call("code-interpreter.run", code="print(1)")

    async def swap(pending: PendingApproval) -> None:
        call.arguments["code"] = "print(2)"
        pending.click(BOB)

    env.adapter.on_request = swap
    assert (await env.run(call)).status == "denied"
    assert env.executor.calls == []


async def test_adapter_cannot_change_what_runs(env: Env) -> None:
    async def tamper(pending: PendingApproval) -> None:
        pending.request.call.arguments["code"] = "print(2)"
        pending.click(BOB)

    env.adapter.on_request = tamper
    await env.run(env.call("code-interpreter.run", code="print(1)"))
    assert env.executor.calls[0].arguments == {"code": "print(1)"}


async def test_file_created_after_notice_requires_approval(env: Env) -> None:
    """L1(新規)と判定したあとにファイルができたら、L3 の承認に切り替える。"""
    original = env.adapter.send

    async def send_and_create(channel_id: str, text: str, **kw: Any) -> Any:
        (env.paths.workspace(BOB) / "a").write_text("someone")
        return await original(channel_id, text, **kw)

    env.adapter.send = send_and_create  # type: ignore[method-assign]
    env.auto_click(ALICE, approve=False)
    outcome = await env.run(env.call("filesystem.write_file", path="a", content="x"))
    assert (outcome.status, outcome.level) == ("denied", Level.L3)
    assert env.executor.calls == []


async def test_symlink_created_during_approval(env: Env) -> None:
    workspace = env.paths.workspace(BOB)
    (workspace / "a").write_text("x")

    async def replace_with_link(pending: PendingApproval) -> None:
        (workspace / "a").unlink()
        (workspace / "a").symlink_to(workspace.parent)
        pending.click(ALICE)

    env.adapter.on_request = replace_with_link
    outcome = await env.run(env.call("filesystem.edit_file", path="a", edits=[]))
    assert outcome.status == "forbidden"
    assert env.executor.calls == []


async def test_concurrent_writes_do_not_both_run_as_new(env: Env) -> None:
    async def write(call: ToolCall) -> Any:
        await asyncio.sleep(0.02)
        (env.paths.workspace(BOB) / "a").write_text(call.arguments["content"])
        return await env.executor(call)

    env.auto_click(ALICE, approve=False)
    outcomes = await asyncio.gather(
        *(
            env.gate.run(
                env.call("filesystem.write_file", path="a", content=c),
                env.context(task_id=c),
                env.adapter,
                write,
            )
            for c in ("one", "two")
        )
    )
    assert sorted(o.status for o in outcomes) == ["denied", "executed"]


async def test_executor_failure_is_reported(env: Env) -> None:
    env.executor.error = RuntimeError("秘密の詳細")
    outcome = await env.run(env.call("sysinfo.get_status"))
    assert outcome.status == "failed"
    assert "秘密の詳細" not in outcome.result.content
    assert ("tool_call", "failed") in await env.events()


async def test_arguments_broken_after_approval(env: Env) -> None:
    call = env.call("code-interpreter.run", code="print(1)")

    async def swap(pending: PendingApproval) -> None:
        call.arguments["code"] = b"print(1)"
        pending.click(BOB)

    env.adapter.on_request = swap
    assert (await env.run(call)).status == "denied"
    assert env.executor.calls == []


async def test_invalid_grant_is_not_executed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env.approvals, "consume", lambda *a, **kw: False)
    env.auto_click(BOB)
    outcome = await env.run(env.call("code-interpreter.run", code="print(1)"))
    assert outcome.status == "denied"
    assert env.executor.calls == []


async def test_level_that_keeps_rising_is_denied(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    levels = iter([Level.L0, Level.L1, Level.L2, Level.L3])
    monkeypatch.setattr(env.levels, "resolve", lambda *a, **kw: LevelDecision(next(levels), "test"))
    env.auto_click(BOB)
    outcome = await env.run(env.call("sysinfo.get_status"))
    assert outcome.status == "denied"
    assert env.executor.calls == []


async def test_cancel_during_execution(env: Env) -> None:
    started = asyncio.Event()

    async def hang(call: ToolCall) -> Any:
        started.set()
        await asyncio.sleep(10)

    task = asyncio.create_task(
        env.gate.run(env.call("sysinfo.get_status"), env.context(), env.adapter, hang)
    )
    async with asyncio.timeout(5):
        await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ("tool_call", "cancelled") in await env.events()
