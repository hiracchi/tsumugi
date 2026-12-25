"""偽 Adapter から「メッセージ → 認可 → ツール → 承認 → 回答」を通す(7.2 節)。

キューと LLM はまだないので、ハンドラーが LLM の代わりにツール呼び出しを出す。
実行は記録するだけの Executor で、ツールは実際には動かない。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tests.conftest import ALICE, BOB, CHANNEL, GUILD, STRANGER, Env
from tsumugi.core.types import InboundMessage, ToolCall, ToolContext


def wire(env: Env, plan: list[ToolCall]) -> None:
    async def handle(msg: InboundMessage) -> None:
        if not (await env.auth.authorize(msg)).allowed:
            return
        context = ToolContext(
            msg.message_id, msg.principal, msg.platform, msg.channel_id, is_dm=msg.is_dm
        )
        replies = []
        for call in plan:
            outcome = await env.gate.run(call, context, env.adapter, env.executor)
            replies.append(outcome.status)
        await env.adapter.send(msg.channel_id, ",".join(replies))

    env.adapter.handler = handle


def message(principal: str, message_id: str = "m1") -> InboundMessage:
    return InboundMessage(
        "discord", principal, CHANNEL, None, message_id, "指示", command="ai", guild_id=GUILD
    )


async def test_injected_tool_calls_wait_for_the_right_person(env: Env) -> None:
    (env.paths.workspace(BOB) / "notes").write_text("x")
    wire(
        env,
        [
            env.call("filesystem.read_text_file", path="notes"),
            env.call("code-interpreter.run", code="print(1)"),
            env.call("filesystem.edit_file", path="notes", edits=[]),
            env.call("ssh.exec", command="ls"),
        ],
    )
    task = asyncio.create_task(env.adapter.receive(message(BOB)))
    l2 = await env.adapter.next_request()
    assert [c.name for c in env.executor.calls] == ["filesystem.read_text_file"]
    assert not l2.click(ALICE)
    assert l2.click(BOB)
    l3 = await env.adapter.next_request(2)
    assert not l3.click(BOB)
    assert l3.click(ALICE, approve=False)
    async with asyncio.timeout(5):
        await task
    assert env.adapter.sent[-1][1] == "executed,executed,denied,forbidden"
    assert [c.name for c in env.executor.calls] == [
        "filesystem.read_text_file",
        "code-interpreter.run",
    ]
    assert await env.audit.verify()


async def test_stranger_triggers_nothing(env: Env) -> None:
    wire(env, [env.call("sysinfo.get_status")])
    await env.adapter.receive(message(STRANGER))
    assert env.executor.calls == []
    assert env.adapter.sent == []
    assert await env.events() == [("access_denied", "denied")]


async def test_users_and_instances_do_not_mix(make_env: Callable[..., Any], tmp_path: Path) -> None:
    one: Env = await make_env(data_dir=tmp_path / "one")
    two: Env = await make_env(data_dir=tmp_path / "two")
    (one.paths.workspace(ALICE) / "private").write_text("alice")
    other = str(one.paths.workspace(ALICE) / "private")
    for env in (one, two):
        outcome = await env.run(env.call("filesystem.read_text_file", path=other), BOB)
        assert outcome.status == "forbidden"
        assert env.executor.calls == []
    assert not (two.paths.workspace(ALICE) / "private").exists()
