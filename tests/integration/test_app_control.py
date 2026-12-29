"""制御コマンド、取り消し、強制終了、再起動(docs/DESIGN.md 2.5 節、6.3 節)。"""

from __future__ import annotations

import asyncio
import os
import signal

import pytest

from tests.conftest import ALICE, BOB, DAVE
from tests.fakes.llm import FakeLLM, text, tool
from tests.integration.harness import Factory, Harness, raw_config
from tsumugi import app as assembly
from tsumugi.config.loader import LoadedConfig
from tsumugi.config.models import TsumugiConfig
from tsumugi.core.types import Attachment


def task_id(harness: Harness, index: int = 0) -> str:
    return str(harness.core.queue.list_jobs()[index].id)


async def wait_until(condition: object) -> None:
    async with asyncio.timeout(10):
        # 状態の変化を待つだけなので、短い間隔で調べる
        while not condition():  # type: ignore[operator]  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_queue_cancel_defer_and_ownership(harness: Harness) -> None:
    gate = asyncio.Event()
    harness.local_llm.script = [gate, text("1"), text("3")]
    await harness.send(BOB, "1")
    await harness.send(BOB, "2")
    await harness.send(BOB, "3")
    await harness.send(BOB, "4")
    assert "3 件まで" in harness.adapter.sent[-1][1]
    first, second, third = (j.id for j in harness.core.queue.list_jobs())
    listing = await harness.command(DAVE, "queue")
    assert "実行中" in listing
    assert "待機中" in listing
    assert "bob" in listing
    assert "自分のタスクだけ" in await harness.command(DAVE, "cancel", task_id=second)
    assert "自分のタスクだけ" in await harness.command(DAVE, "defer", task_id=second)
    assert "末尾" in await harness.command(BOB, "defer", task_id=second)
    assert [j.id for j in harness.core.queue.list_jobs()] == [first, third, second]
    assert "今の状態" in await harness.command(BOB, "cancel", task_id=first)
    assert "取り消しました" in await harness.command(ALICE, "cancel", task_id=second)
    assert "ありません" in await harness.command(BOB, "cancel", task_id=second)
    assert "ありません" in await harness.command(BOB, "defer", task_id="none")
    gate.set()
    await harness.idle()
    assert harness.answers() == [f"タスク {second}: 取り消しました", "1", "3"]
    assert "タスクはありません" in await harness.command(BOB, "queue")
    events = await harness.events()
    assert ("task_cancelled", "cancelled") in events


async def test_cancel_while_waiting_for_approval(harness: Harness) -> None:
    harness.local_llm.script = [tool("filesystem.edit_file", path="a", edits=[]), text("次")]
    await harness.send(BOB, "直して")
    pending = await harness.adapter.next_request()
    await harness.send(DAVE, "別の依頼")  # 承認待ちはスロットを手放すので、先に進む
    # 返事を出した直後は、まだ dave のタスクが一覧の先頭に残っていることがある
    await wait_until(lambda: "次" in harness.answers() and len(harness.core.queue.list_jobs()) == 1)
    waiting = task_id(harness)
    assert harness.core.queue.list_jobs()[0].status == "awaiting_approval"
    assert "取り消しました" in await harness.command(BOB, "cancel", task_id=waiting)
    await harness.idle()
    assert not pending.click(ALICE) or harness.mcp.called() == []
    assert harness.mcp.called() == []
    assert await harness.rows("SELECT decision FROM approvals") == [("cancelled",)]
    events = await harness.events()
    assert ("approval_denied", "cancelled") in events
    assert ("tool_call", "cancelled") in events
    assert ("task_cancelled", "cancelled") in events
    assert await harness.core.audit.verify()


async def test_approved_task_resumes_before_queued_ones(harness: Harness) -> None:
    gate = asyncio.Event()
    harness.local_llm.script = [
        tool("filesystem.edit_file", path="a", edits=[]),  # bob
        gate,
        text("dave"),
        text("bob"),
        text("alice"),
    ]
    await harness.send(BOB, "直して")
    pending = await harness.adapter.next_request()
    await harness.send(DAVE, "dave")
    await harness.send(ALICE, "alice")
    pending.click(ALICE)
    await asyncio.sleep(0.05)
    assert harness.mcp.called() == []  # スロットが空くまで、再開しない
    gate.set()
    await harness.idle()
    assert harness.answers() == ["dave", "bob", "alice"]


async def test_kill(harness: Harness) -> None:
    harness.mcp.block = asyncio.Event()
    harness.local_llm.script = [tool("wikipedia.search_wikipedia", query="x")]
    await harness.send(BOB, "調べて")
    await wait_until(lambda: harness.mcp.calls)
    assert "この操作は利用できません" not in await harness.command(ALICE, "queue")
    await harness.send(BOB, "", command="kill")  # member は使えない
    assert harness.core.queue.list_jobs()
    running = task_id(harness)
    assert running in await harness.command(ALICE, "kill")
    await harness.idle()
    assert "強制終了しました" in harness.answers()[-1]
    assert await harness.rows("SELECT status FROM tasks") == [("killed",)]
    events = await harness.events()
    assert ("tool_call", "cancelled") in events
    assert ("task_cancelled", "killed") in events
    assert "実行中のタスクはありません" in await harness.command(ALICE, "kill")


async def test_task_timeout(make: Factory) -> None:
    harness = await make(change=lambda c: c.update(queue={"task_timeout_sec": 1}))
    harness.local_llm.script = [asyncio.Event()]
    assert "時間切れ" in await harness.ask()
    assert await harness.rows("SELECT status FROM tasks") == [("failed",)]
    assert ("task_cancelled", "timeout") in await harness.events()


async def test_restart_restores_queued_and_interrupts_the_rest(make: Factory) -> None:
    first = await make()
    first.local_llm.script = [
        tool("filesystem.edit_file", path="a", edits=[]),  # bob: 承認待ち
        asyncio.Event(),  # dave: 実行中
    ]
    await first.send(BOB, "承認待ち")
    await first.adapter.next_request()
    first.local_llm.started.clear()
    await first.send(DAVE, "実行中")
    await wait_until(lambda: len(first.local_llm.calls) == 2)
    await first.send(ALICE, "待機中")
    await first.core.stop()
    assert first.local_llm.closed
    assert all(s.stopped for s in first.mcp.servers)

    second = await make(local=FakeLLM(text("復元した回答")), start=False)
    rows = await second.rows("SELECT principal, status FROM tasks ORDER BY position")
    assert rows == [(BOB, "interrupted"), (DAVE, "interrupted"), (ALICE, "queued")]
    assert await second.rows("SELECT decision FROM approvals") == [("cancelled",)]
    await second.core.start()
    await second.idle()
    assert second.answers() == ["復元した回答"]
    assert second.local_llm.calls[0].messages[-1].content == "待機中"
    assert await second.core.audit.verify()


async def test_restart_after_crash(make: Factory) -> None:
    first = await make()
    async with first.core.store.transaction() as conn:
        for number, (principal, status, payload) in enumerate(
            [
                (BOB, "running", '{"text": "a", "guild_id": "0000000000000000001"}'),
                (BOB, "awaiting_approval", '{"text": "b"}'),
                ("discord:0000000000000000009", "queued", '{"text": "c"}'),
                (BOB, "queued", '{"text": "d", "attachments": 1}'),
            ]
        ):
            await conn.execute(
                "INSERT INTO tasks (id, principal, platform, channel_id, preset, status,"
                " created_at, position, payload, ack_message_id)"
                " VALUES (?, ?, 'discord', '0000000000000000002', 'fast', ?, '', ?, ?, '1')",
                (f"t{number}", principal, status, number, payload),
            )
        await conn.execute(
            "INSERT INTO approvals (id, task_id, tool_name, level, args_hash, requester,"
            " requested_at) VALUES ('a', 't1', 'x.y', 3, 'h', ?, '')",
            (BOB,),
        )
    await first.core.stop()
    second = await make()
    await second.idle()
    assert await second.rows("SELECT status FROM tasks ORDER BY position") == [
        ("interrupted",),
        ("interrupted",),
        ("cancelled",),
        ("interrupted",),
    ]
    assert await second.rows("SELECT decision FROM approvals") == [("cancelled",)]
    assert second.local_llm.calls == []
    assert "再起動で中断" in second.adapter.sent[0][1]


async def test_model_command(harness: Harness) -> None:
    listing = await harness.command(BOB, "model")
    assert "fast" in listing
    assert "cloud(クラウド)" in listing
    await harness.send(BOB, "", command="model", args={"preset": "vision"})  # member は不可
    assert "既定のプリセット: fast" in await harness.command(BOB, "model")
    assert "vision にしました" in await harness.command(ALICE, "model", preset="vision")
    assert "プリセットはありません" in await harness.command(ALICE, "model", preset="none")
    await harness.ask(BOB)
    assert harness.local_llm.calls[-1].model == "m-vision"
    assert "config_changed" in [e for e, _ in await harness.events()]


async def test_bodylog_and_audit_go_to_dm(harness: Harness) -> None:
    async def fetch() -> bytes:
        return b"attached"

    await harness.ask(BOB, "記録される指示", attachments=[Attachment("a.txt", 8, None, fetch)])
    row = await harness.rows("SELECT id FROM tasks")
    assert "DM に送りました" in await harness.command(ALICE, "bodylog", task_id=row[0][0])
    assert [(p, n) for p, n, _ in harness.adapter.dm_files] == [
        (ALICE, f"bodylog-{row[0][0]}.txt"),
        (ALICE, "0-a.txt"),
    ]
    assert "記録される指示" in harness.adapter.dm_files[0][2].decode()
    assert "使い方" in await harness.command(ALICE, "bodylog")
    assert "記録はありません" in await harness.command(ALICE, "bodylog", task_id="none")
    assert "DM に送りました" in await harness.command(ALICE, "audit")
    assert "bodylog_viewed" in harness.adapter.dm_files[-1][2].decode()
    assert all("記録される指示" not in t for _, t in harness.adapter.sent)

    harness.adapter.dm_fails.add(ALICE)
    assert "送れません" in await harness.command(ALICE, "audit")
    assert "送れません" in await harness.command(ALICE, "bodylog", task_id=row[0][0])
    # member は使えない
    before = len(harness.adapter.sent)
    await harness.send(BOB, "", command="bodylog", args={"task_id": row[0][0]})
    await harness.send(BOB, "", command="audit")
    assert len(harness.adapter.sent) == before


async def test_restart_command_stops_the_app(make: Factory) -> None:
    harness = await make(start=False)
    running = asyncio.create_task(assembly.run_app(harness.core))
    await wait_until(lambda: harness.adapter.handler is not None)
    handler = harness.adapter.handler
    assert handler is not None
    await handler(harness.message(ALICE, "", command="restart"))
    async with asyncio.timeout(10):
        assert await running == assembly.RESTART_EXIT_CODE
    assert harness.adapter.handler is None


async def test_signal_stops_the_app(make: Factory) -> None:
    harness = await make(start=False)
    running = asyncio.create_task(assembly.run_app(harness.core))
    await wait_until(lambda: harness.adapter.handler is not None)
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(10):
        assert await running == 0


async def test_signal_during_start_cancels_start_and_stops(
    make: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await make(start=False)
    original_stop = harness.core.stop
    entered, cancelled, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def start() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def stop() -> None:
        await original_stop()
        stopped.set()

    monkeypatch.setattr(harness.core, "start", start)
    monkeypatch.setattr(harness.core, "stop", stop)
    running = asyncio.create_task(assembly.run_app(harness.core))
    await entered.wait()
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(1):
        assert await running == 0
    assert cancelled.is_set()
    assert stopped.is_set()


async def test_outer_cancel_during_startup_stop_is_not_swallowed(
    make: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await make(start=False)
    original_stop = harness.core.stop
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleaned, stopped = asyncio.Event(), asyncio.Event()

    async def start() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            cleaned.set()
            raise

    async def stop() -> None:
        await original_stop()
        stopped.set()

    monkeypatch.setattr(harness.core, "start", start)
    monkeypatch.setattr(harness.core, "stop", stop)
    running = asyncio.create_task(assembly.run_app(harness.core))
    await entered.wait()
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(1):
        await cleaning.wait()
    running.cancel()
    await asyncio.sleep(0)
    release.set()
    async with asyncio.timeout(1):
        with pytest.raises(asyncio.CancelledError):
            await running
    # 起動の後片付けは中断されず、全体の停止まで進む
    assert cleaned.is_set()
    assert stopped.is_set()


@pytest.mark.parametrize("stage", ["mcp", "adapter"])
async def test_interrupted_notice_survives_a_stop_during_startup(
    make: Factory, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    first = await make()
    async with first.core.store.transaction() as conn:
        await conn.execute(
            "INSERT INTO tasks (id, principal, platform, channel_id, preset, status,"
            " created_at, position, payload)"
            " VALUES ('t0', ?, 'discord', '0000000000000000002', 'fast', 'running', '', 1,"
            ' \'{"text": "secret-body", "guild_id": "0000000000000000001"}\')',
            (BOB,),
        )
    await first.core.stop()

    second = await make(start=False)
    entered = asyncio.Event()

    async def hang(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    target = second.core.mcp if stage == "mcp" else second.adapter
    monkeypatch.setattr(target, "start", hang)
    starting = asyncio.create_task(second.core.start())
    async with asyncio.timeout(5):
        await entered.wait()
    starting.cancel()
    await asyncio.gather(starting, return_exceptions=True)
    assert second.adapter.sent == []
    await second.core.stop()

    third = await make()
    assert [t for _, t in third.adapter.sent if "再起動で中断" in t and "t0" in t]
    # 本文は、中断を確定した時点で消す。通知のあとは、何も残さない
    assert await third.rows("SELECT status, payload FROM tasks") == [("interrupted", None)]
    assert (await third.events()).count(("task_cancelled", "interrupted")) == 1
    await third.core.stop()

    fourth = await make()
    assert fourth.adapter.sent == []


async def test_interrupted_row_keeps_no_body_before_notice(
    make: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await make()
    async with first.core.store.transaction() as conn:
        await conn.execute(
            "INSERT INTO tasks (id, principal, platform, channel_id, preset, status,"
            " created_at, position, payload)"
            " VALUES ('t0', ?, 'discord', '0000000000000000002', 'fast', 'running', '', 1,"
            ' \'{"text": "secret-body"}\')',
            (BOB,),
        )
    await first.core.stop()
    second = await make(start=False)

    async def fail(*args: object) -> None:
        raise RuntimeError("起動失敗")

    monkeypatch.setattr(second.adapter, "start", fail)
    with pytest.raises(RuntimeError, match="起動失敗"):
        await second.core.start()
    [(status, payload)] = await second.rows("SELECT status, payload FROM tasks")
    assert status == "interrupted"
    assert "secret-body" not in payload


async def test_start_failure_still_propagates(
    make: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await make(start=False)
    original_stop = harness.core.stop
    stopped = asyncio.Event()

    async def start() -> None:
        raise RuntimeError("起動失敗")

    async def stop() -> None:
        await original_stop()
        stopped.set()

    monkeypatch.setattr(harness.core, "start", start)
    monkeypatch.setattr(harness.core, "stop", stop)
    with pytest.raises(RuntimeError, match="起動失敗"):
        await assembly.run_app(harness.core)
    assert stopped.is_set()


async def test_adapters_must_match_config(harness: Harness) -> None:
    config = TsumugiConfig.model_validate(raw_config(harness.data_dir / "x"))
    with pytest.raises(ValueError, match="Adapter"):
        await assembly.App.build(
            LoadedConfig(config, harness.data_dir, env={"T_HMAC": "k" * 32}), []
        )


async def test_adapter_errors_are_contained(make: Factory) -> None:
    harness = await make("personal")
    harness.adapter.send_error = RuntimeError("送れない")
    await harness.send(BOB, "やって")
    harness.adapter.send_error = None
    await harness.idle()
    assert harness.local_llm.calls == []
    assert await harness.rows("SELECT status FROM tasks") == [("failed",)]


async def test_kill_after_the_answer_keeps_the_answer(harness: Harness) -> None:
    blocked = asyncio.Event()

    async def slow_append(*args: object, **kwargs: object) -> None:
        blocked.set()
        await asyncio.Event().wait()

    harness.core._runner._history.append = slow_append
    harness.local_llm.script = [text("回答")]
    await harness.send(BOB, "x")
    async with asyncio.timeout(10):
        await blocked.wait()
    await harness.command(ALICE, "kill")
    await harness.idle()
    assert harness.answers() == ["回答"]
