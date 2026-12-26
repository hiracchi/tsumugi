"""独立レビューの指摘(承認で内容を確認できること、記録の欠け)。"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from tests.conftest import ALICE, BOB
from tests.fakes.llm import text, tool
from tests.integration.harness import Harness
from tests.integration.test_app_flow import attachment, pdf_attachment
from tsumugi.core.types import ToolCall

LONG = "a" * 900 + "中央の内容" + "b" * 900


async def test_cloud_approval_carries_everything_that_is_sent(harness: Harness) -> None:
    files = [attachment("memo.txt", b"secret memo"), pdf_attachment("p.pdf", "Hello PDF")]
    await harness.send(BOB, LONG, args={"preset": "cloud"}, attachments=files)
    request = (await harness.adapter.next_request()).request
    assert "中央の内容" not in request.summary
    assert request.full_text is not None
    assert "中央の内容" in request.full_text
    sent = {f.filename: f.data for f in request.files}
    assert sent["memo.txt"] == b"secret memo"
    assert sent["p.pdf"].startswith(b"%PDF")
    assert b"Hello PDF" in sent["p.pdf.txt"]  # LLM に送るのは、抽出したテキスト
    harness.adapter.requests[0].click(ALICE)
    await harness.idle()
    assert "secret memo" in harness.cloud_llm.calls[0].messages[-1].content


async def test_cloud_task_is_refused_when_the_adapter_cannot_attach(harness: Harness) -> None:
    harness.adapter.cannot_attach = True
    answer = await harness.ask(
        BOB, "調べて", args={"preset": "cloud"}, attachments=[attachment("a.txt", b"x")]
    )
    assert "承認されなかった" in answer
    assert harness.cloud_llm.calls == []


async def test_long_tool_arguments_are_given_in_full(harness: Harness) -> None:
    harness.local_llm.script = [
        tool("filesystem.edit_file", path="a", edits=[{"oldText": "x", "newText": LONG}]),
        tool("filesystem.write_file", path="w", content=LONG),
        tool("filesystem.write_file", path="w", content=LONG + "2"),
        tool("filesystem.edit_file", path="a", edits=[]),
    ]
    (harness.core.queue._store.path.parent / "workspace").mkdir(exist_ok=True)
    workspace = harness.data_dir / "workspace" / BOB.replace(":", "_")
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    (workspace / "w").write_text("old")
    harness.on_approval(ALICE)
    await harness.ask()
    requests = [p.request for p in harness.adapter.requests]
    assert "中央の内容" in (requests[0].full_text or "")
    assert "中央の内容" in (requests[1].full_text or "")
    assert requests[-1].full_text is None  # 省略がなければ、付けない


async def test_replaced_attachment_invalidates_the_approval(harness: Harness) -> None:
    approvals = harness.core._approvals
    call = ToolCall("llm", "llm.cloud_task", {"prompt": "x"})
    from tsumugi.core.types import ApprovalFile, Level, ToolContext

    context = ToolContext("t", BOB, "discord", "0000000000000000002", is_dm=False)
    harness.on_approval(ALICE)
    for current, valid in ((b"original", True), (b"replaced", False)):
        request = approvals.build_request(
            call, Level.L3, context, files=(ApprovalFile("a.txt", b"original"),)
        )
        assert request.args_hash != approvals.build_request(call, Level.L3, context).args_hash
        result = await approvals.handle(harness.adapter, context, request)
        assert result.decision == "approved"
        used = approvals.consume(
            request.approval_id,
            call,
            context=context,
            level=Level.L3,
            files=(ApprovalFile("a.txt", current),),
        )
        assert used is valid
    assert hashlib.sha256(b"original").digest() != hashlib.sha256(b"replaced").digest()


async def test_tool_result_is_kept_when_cancelled_right_after_execution(
    harness: Harness,
) -> None:
    audit = harness.core.audit
    record = audit.record
    running: list[asyncio.Task[Any]] = []

    async def cancel_on_success(event: str, **kwargs: Any) -> int:
        if event == "tool_call" and kwargs.get("status") == "success":
            task = harness.core.queue.list_jobs()[0].task
            assert task is not None
            running.append(task)
            task.cancel()
        row: int = await record(event, **kwargs)
        return row

    audit.record = cancel_on_success
    harness.mcp.results["wikipedia.search_wikipedia"] = "実行の結果"
    harness.local_llm.script = [tool("wikipedia.search_wikipedia", query="x"), text("続き")]
    await harness.send(BOB, "x")
    await harness.idle()
    assert running
    rows = await harness.core.bodylog._store.fetchall(
        "SELECT content FROM body_records WHERE kind = 'tool_result'"
    )
    assert [r["content"] for r in rows] == ["実行の結果"]


async def test_calls_over_the_limit_are_recorded(harness: Harness) -> None:
    from tsumugi.core.llm.base import LLMReply

    calls = tuple(tool("sysinfo.get_status", n=i).tool_calls[0] for i in range(10))
    broken = LLMReply("", (*calls, tool("sysinfo.get_status").tool_calls[0]))
    harness.local_llm.script = [broken, text("終わり")]
    assert await harness.ask() == "終わり"
    rows = await harness.rows(
        "SELECT COUNT(*) FROM audit_events WHERE event = 'tool_call' AND status = 'not_executed'"
    )
    assert rows == [(3,)]
    bodies = await harness.core.bodylog._store.fetchall(
        "SELECT COUNT(*) AS n FROM body_records WHERE kind = 'tool_args'"
    )
    assert bodies[0]["n"] == 11


async def test_history_clear_during_a_running_task(harness: Harness) -> None:
    gate = asyncio.Event()
    harness.local_llm.script = [gate, text("回答")]
    await harness.send(BOB, "消すはずの話")
    await harness.local_llm.started.wait()
    await harness.command(BOB, "history", action="clear")
    gate.set()
    await harness.idle()
    assert await harness.rows("SELECT content FROM messages") == []
