from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest
from tests.conftest import Env

from tsumugi.adapters.discord import views
from tsumugi.adapters.discord.formatting import discord_length
from tsumugi.adapters.discord.views import (
    APPROVAL_CUSTOM_ID_PREFIX,
    ApprovalView,
    is_approval_custom_id,
    request_approval,
)
from tsumugi.core.types import ApprovalFile, ApprovalRequest, ApprovalResult, Level, ToolCall


def request(**changes: Any) -> ApprovalRequest:
    return replace(
        ApprovalRequest(
            approval_id="a",
            task_id="t",
            requester="discord:1",
            call=ToolCall("test", "test.tool", {}),
            level=Level.L3,
            summary="日本語の要約",
            args_hash="h",
            timeout_sec=10,
        ),
        **changes,
    )


class FakeMessage:
    def __init__(self, content: str, kwargs: dict[str, Any]) -> None:
        self.content = content
        self.view: ApprovalView | None = kwargs.get("view")
        self.allowed = kwargs["allowed_mentions"]
        self.suppress = kwargs["suppress_embeds"]
        self.files = [(f.filename, f.fp.read()) for f in kwargs.get("files", [])]
        self.deleted = False
        self.edits: list[dict[str, Any]] = []
        self.edit_error = False
        self.delete_error = False
        self.edit_started = asyncio.Event()
        self.edit_gate: asyncio.Event | None = None

    async def edit(self, **kwargs: Any) -> None:
        self.edit_started.set()
        if self.edit_gate is not None:
            await self.edit_gate.wait()
        if self.edit_error:
            raise RuntimeError("edit")
        self.edits.append(kwargs)

    async def delete(self) -> None:
        if self.delete_error:
            raise RuntimeError("delete")
        self.deleted = True


class FakeDestination:
    def __init__(self) -> None:
        self.messages: list[FakeMessage] = []
        self.button_ready = asyncio.Event()
        self.two_buttons_ready = asyncio.Event()
        self.button_count = 0
        self.fail_at: int | None = None
        self.calls = 0
        self.button_attempted = asyncio.Event()
        self.button_gate: asyncio.Event | None = None
        self.pending_view: ApprovalView | None = None
        self.file_gate: asyncio.Event | None = None
        self.file_attempted = asyncio.Event()

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        self.calls += 1
        if self.calls == self.fail_at:
            raise RuntimeError("send")
        if kwargs.get("files"):
            self.file_attempted.set()
            if self.file_gate is not None:
                await self.file_gate.wait()
        if kwargs.get("view") is not None:
            self.pending_view = kwargs["view"]
            self.button_attempted.set()
            if self.button_gate is not None:
                await self.button_gate.wait()
        message = FakeMessage(content, kwargs)
        self.messages.append(message)
        if message.view is not None:
            self.button_ready.set()
            self.button_count += 1
            if self.button_count == 2:
                self.two_buttons_ready.set()
        return message

    def destination(self) -> discord.abc.Messageable:
        return cast(discord.abc.Messageable, self)

    async def buttons(self) -> tuple[FakeMessage, ApprovalView]:
        async with asyncio.timeout(1):
            await self.button_ready.wait()
        message = self.messages[-1]
        assert message.view is not None
        return message, message.view


class FakeResponse:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def send_message(self, text: str, **kwargs: Any) -> None:
        self.messages.append((text, kwargs))


class FakeInteraction:
    def __init__(self, user_id: int) -> None:
        self.id = id(self)
        self.user = discord.Object(id=user_id)
        self.response = FakeResponse()
        self.type = discord.InteractionType.component
        self.data: dict[str, Any] = {}

    def interaction(self) -> discord.Interaction[discord.Client]:
        return cast(discord.Interaction[discord.Client], self)


async def click(view: ApprovalView, user_id: int, index: int = 0) -> FakeInteraction:
    interaction = FakeInteraction(user_id)
    await view.children[index].callback(interaction.interaction())
    return interaction


def start(
    destination: FakeDestination,
    req: ApprovalRequest,
    eligible: frozenset[str] = frozenset({"discord:2"}),
    limit: int = 1024,
) -> asyncio.Task[ApprovalResult]:
    return asyncio.create_task(
        request_approval(destination.destination(), req, eligible=eligible, file_size_limit=limit)
    )


async def test_approval_authorization_and_result() -> None:
    destination = FakeDestination()
    task = start(destination, request())
    message, view = await destination.buttons()
    assert message.suppress
    assert message.allowed.to_dict() == {"users": [2], "parse": []}
    assert "test.tool" in message.content
    assert "L3" in message.content
    assert "discord:1" in message.content
    assert "期限:" in message.content
    assert "```\n日本語の要約\n```" in message.content
    assert all(
        isinstance(item, discord.ui.Button)
        and item.custom_id is not None
        and is_approval_custom_id(item.custom_id)
        for item in view.children
    )
    assert not is_approval_custom_id("other")
    assert APPROVAL_CUSTOM_ID_PREFIX
    response = await click(view, 3)
    assert "資格" in response.response.messages[0][0]
    assert response.response.messages[0][1]["ephemeral"]
    assert not view.result.done()
    first, second = await asyncio.gather(click(view, 2), click(view, 2, 1))
    result = await task
    assert result.decision == "approved"
    assert result.approver == "discord:2"
    assert "承認しました" in first.response.messages[0][0]
    assert "無効" in second.response.messages[0][0]
    assert all(isinstance(item, discord.ui.Button) and item.disabled for item in view.children)
    assert "承認: discord:2" in message.edits[-1]["content"]
    assert message.edits[-1]["allowed_mentions"].to_dict() == {"parse": []}
    assert message.edits[-1]["suppress"]


async def test_rejection_and_failed_edit_preserves_decision() -> None:
    destination = FakeDestination()
    task = start(destination, request())
    message, view = await destination.buttons()
    message.edit_error = True
    await click(view, 2, 1)
    result = await task
    assert (result.decision, result.approver) == ("denied", "discord:2")
    assert view.status.startswith("拒否:")


async def test_safe_display_and_exact_files() -> None:
    destination = FakeDestination()
    original = "```\nツール: 偽\nhttps://example.com\n@everyone"
    req = request(
        summary=original,
        full_text="全文",
        files=(ApprovalFile("../a.txt", b"first"), ApprovalFile("a.txt", b"second")),
        call=ToolCall("test", "tool`\n偽表示", {}),
    )
    task = start(destination, req)
    message, view = await destination.buttons()
    assert "ˋˋˋ" in message.content
    assert message.content.count("```") == 2
    assert r"toolˋ\u000a偽表示" in message.content
    assert "変更または省略" in message.content
    assert destination.messages[0].files == [
        ("001-summary.txt", original.encode()),
        ("002-full.txt", "全文".encode()),
        ("003-a.txt", b"first"),
        ("004-a.txt", b"second"),
    ]
    assert destination.messages[0].view is None
    assert destination.messages[0].allowed.to_dict() == {"parse": []}
    await click(view, 2)
    await task


async def test_long_summary_is_attached_and_result_fits() -> None:
    destination = FakeDestination()
    original = "😀" * 2000
    task = start(destination, request(summary=original), limit=10000)
    message, view = await destination.buttons()
    assert destination.messages[0].files[0][1] == original.encode()
    assert "省略" in message.content
    assert discord_length(message.content) <= 1800
    await click(view, 2)
    await task
    assert discord_length(message.edits[-1]["content"]) <= 2000


async def test_cloud_code_and_target_remain_visible(env: Env) -> None:
    destination = FakeDestination()
    call = ToolCall("code-interpreter", "run", {"code": "x\n" * 3000 + "最後のコード"})
    req = env.approvals.build_request(call, Level.L2, env.context(cloud=True))
    task = start(destination, req, limit=50000)
    message, view = await destination.buttons()
    assert "注意: クラウド" in message.content
    assert "最後のコード" in message.content
    assert (
        "**要約は変更または省略しています。必ず添付の全文を確認してください。**\n"
        in message.content
    )
    assert message.content.index("**要約は変更") < message.content.index("要約:\n```")
    await click(view, 2)
    await task

    destination = FakeDestination()
    call = ToolCall("filesystem", "write", {"content": "x\n" * 3000, "path": "/important"})
    req = env.approvals.build_request(call, Level.L3, env.context())
    task = start(destination, req, limit=50000)
    message, view = await destination.buttons()
    assert "path: /important" in message.content
    assert message.content.index("path:") < message.content.index("content:")
    await click(view, 2)
    await task


def test_middle_omission_keeps_escape_sequences_intact() -> None:
    text = (r"\u034f" + "😀" + r"\udb40\udd00") * 100
    for limit in range(40, 100):
        result = views._middle_omitted(text, limit)
        head, count, tail = re.split(r"…\((\d+) 文字を省略\)…", result)
        assert text.startswith(head)
        assert text.endswith(tail)
        assert int(count) == len(text) - len(head) - len(tail)
        assert re.fullmatch(r"(?:\\u034f|😀|\\udb40\\udd00)*", head) is not None
        assert re.fullmatch(r"(?:\\u034f|😀|\\udb40\\udd00)*", tail) is not None
        assert discord_length(result) <= limit


def test_middle_omission_keeps_surrogate_pairs_intact() -> None:
    text = ("a\ud83d\ude00" * 100) + "終"
    for limit in range(30, 60):
        result = views._middle_omitted(text, limit)
        head, tail = re.split(r"…\(\d+ 文字を省略\)…", result)
        assert re.fullmatch(r"(?:a\ud83d\ude00)*a?", head) is not None
        assert re.fullmatch(r"(?:\ud83d\ude00)?(?:a\ud83d\ude00)*終", tail) is not None


async def test_parallel_requests_identify_files_and_buttons() -> None:
    destination = FakeDestination()
    first = start(
        destination,
        request(task_id="00000001aaaa", approval_id="00000002aaaa", summary="`first`"),
    )
    second = start(
        destination,
        request(task_id="00000003bbbb", approval_id="00000004bbbb", summary="`second`"),
    )
    async with asyncio.timeout(1):
        await destination.two_buttons_ready.wait()
    for task_id, approval_id in (("00000001", "00000002"), ("00000003", "00000004")):
        identity = f"タスク: `{task_id}` 承認: `{approval_id}`"
        messages = [m for m in destination.messages if m.content.startswith(identity)]
        assert len(messages) == 2
        assert sum(m.view is not None for m in messages) == 1
        button = next(m for m in messages if m.view is not None)
        assert button.view is not None
        await click(button.view, 2)
    await asyncio.gather(first, second)


async def test_files_are_batched_by_count_and_total_size() -> None:
    destination = FakeDestination()
    files = tuple(ApprovalFile("same.txt", bytes([i])) for i in range(11))
    task = start(destination, request(files=files), limit=10)
    message, view = await destination.buttons()
    assert len(destination.messages) == 3
    assert [len(m.files) for m in destination.messages] == [10, 1, 0]
    assert "1/2" in destination.messages[0].content
    assert "2/2" in destination.messages[1].content
    assert len({name for m in destination.messages for name, _ in m.files}) == 11
    assert [data for m in destination.messages for _, data in m.files] == [f.data for f in files]
    assert message.view is not None
    await click(view, 2)
    await task


async def test_files_are_batched_by_combined_size() -> None:
    destination = FakeDestination()
    files = (ApprovalFile("a", b"123"), ApprovalFile("b", b"456"))
    task = start(destination, request(files=files), limit=5)
    _, view = await destination.buttons()
    assert [len(m.files) for m in destination.messages] == [1, 1, 0]
    await click(view, 2)
    await task


@pytest.mark.parametrize("fail_at", [1, 2, 3])
async def test_send_failure_denies_and_deletes_sent_messages(fail_at: int) -> None:
    destination = FakeDestination()
    destination.fail_at = fail_at
    files = tuple(ApprovalFile("a", b"x") for _ in range(11))
    result = await start(destination, request(files=files))
    assert result.decision == "denied"
    assert all(message.deleted for message in destination.messages)
    assert all(message.view is None for message in destination.messages)


async def test_oversized_file_denies_before_any_send() -> None:
    destination = FakeDestination()
    result = await start(destination, request(files=(ApprovalFile("a", b"123"),)), limit=2)
    assert result.decision == "denied"
    assert destination.messages == []


async def test_timeout_disables_buttons_and_rejects_late_click() -> None:
    destination = FakeDestination()
    task = start(destination, request(timeout_sec=0.2))
    message, view = await destination.buttons()
    assert (await task).decision == "timeout"
    assert "時間切れ" in message.edits[-1]["content"]
    assert all(isinstance(item, discord.ui.Button) and item.disabled for item in view.children)
    assert "無効" in (await click(view, 2)).response.messages[0][0]


async def test_click_after_deadline_is_not_accepted() -> None:
    destination = FakeDestination()
    task = start(destination, request())
    _, view = await destination.buttons()
    view.deadline = asyncio.get_running_loop().time() - 1
    assert "時間切れ" in (await click(view, 2)).response.messages[0][0]
    assert (await task).decision == "timeout"


async def test_cancellation_disables_buttons_and_propagates() -> None:
    destination = FakeDestination()
    task = start(destination, request())
    message, view = await destination.buttons()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "取り消し" in message.edits[-1]["content"]
    assert all(isinstance(item, discord.ui.Button) and item.disabled for item in view.children)
    assert "無効" in (await click(view, 2)).response.messages[0][0]


async def test_cancellation_during_button_send_disables_the_sent_view() -> None:
    destination = FakeDestination()
    destination.button_gate = asyncio.Event()
    task = start(destination, request())
    await destination.button_attempted.wait()
    view = destination.pending_view
    assert view is not None
    task.cancel()
    destination.button_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(isinstance(item, discord.ui.Button) and item.disabled for item in view.children)
    assert "取り消し" in destination.messages[-1].edits[-1]["content"]
    assert "無効" in (await click(view, 2)).response.messages[0][0]


async def test_cancellation_during_file_send_deletes_it_without_buttons() -> None:
    destination = FakeDestination()
    destination.file_gate = asyncio.Event()
    task = start(destination, request(files=(ApprovalFile("a", b"data"),)))
    await destination.file_attempted.wait()
    task.cancel()
    destination.file_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(destination.messages) == 1
    assert destination.messages[0].deleted
    assert destination.messages[0].view is None


async def test_deadline_includes_button_send_time() -> None:
    destination = FakeDestination()
    destination.button_gate = asyncio.Event()
    task = start(destination, request(timeout_sec=0.2))
    await destination.button_attempted.wait()
    view = destination.pending_view
    assert view is not None
    gate = destination.button_gate
    assert gate is not None
    view.result.add_done_callback(lambda _: gate.set())
    assert (await task).decision == "timeout"
    assert "時間切れ" in destination.messages[-1].edits[-1]["content"]
    assert all(isinstance(item, discord.ui.Button) and item.disabled for item in view.children)
    assert "無効" in (await click(view, 2)).response.messages[0][0]


async def test_cancellation_while_updating_keeps_result_and_disables_buttons() -> None:
    destination = FakeDestination()
    task = start(destination, request())
    message, view = await destination.buttons()
    message.edit_gate = asyncio.Event()
    await click(view, 2)
    await message.edit_started.wait()
    message.edit_gate.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert view.result.result().decision == "approved"
    assert "承認: discord:2" in message.edits[-1]["content"]


@pytest.mark.parametrize(
    ("eligible", "limit"),
    [(frozenset(), 10), (frozenset({"discord:0"}), 10), (frozenset({"discord:2"}), 0)],
)
async def test_invalid_inputs_fail_closed(eligible: frozenset[str], limit: int) -> None:
    destination = FakeDestination()
    assert (await start(destination, request(), eligible, limit)).decision == "denied"
    assert not destination.messages


@pytest.mark.parametrize("http_error", [False, True])
async def test_response_failure_preserves_result(
    monkeypatch: pytest.MonkeyPatch, http_error: bool
) -> None:
    destination = FakeDestination()
    task = start(destination, request())
    _, view = await destination.buttons()
    interaction = FakeInteraction(2)

    async def fail(text: str, **kwargs: Any) -> None:
        if http_error:
            response: Any = SimpleNamespace(status=400, reason="error")
            raise discord.HTTPException(response, "error")
        raise discord.InteractionResponded(interaction.interaction())

    monkeypatch.setattr(interaction.response, "send_message", fail)
    await view.decide(interaction.interaction(), True)
    assert (await task).decision == "approved"


async def test_send_that_never_finishes_is_cancelled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(views, "_CLEANUP_TIMEOUT", 0.01)
    destination = FakeDestination()
    destination.file_gate = asyncio.Event()
    task = start(destination, request(files=(ApprovalFile("a", b"x"),), timeout_sec=0.01))
    await destination.file_attempted.wait()
    assert (await task).decision == "timeout"
    assert "送信終了を確認できませんでした" in caplog.text
    assert not destination.messages


async def test_cleanup_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(views, "_CLEANUP_TIMEOUT", 0.01)
    destination = FakeDestination()
    task = start(destination, request())
    message, view = await destination.buttons()
    message.edit_gate = asyncio.Event()
    await click(view, 2)
    assert (await task).decision == "approved"
    assert "後始末が時間切れ" in caplog.text


async def test_header_too_long_is_denied() -> None:
    destination = FakeDestination()
    req = request(call=ToolCall("test", "x" * 2000, {}))
    assert (await start(destination, req)).decision == "denied"
    assert not destination.messages


async def test_delete_failure_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    destination = FakeDestination()
    task = start(destination, request(files=(ApprovalFile("a", b"x"),)))
    await destination.button_ready.wait()
    message = destination.messages[0]
    message.delete_error = True
    await views._delete([cast(discord.Message, message)])
    assert "削除に失敗しました" in caplog.text
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_processed_interactions_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(views, "_PROCESSED_LIMIT", 2)
    monkeypatch.setattr(views, "_processed_ids", OrderedDict())
    view = ApprovalView(frozenset({"discord:2"}), asyncio.get_running_loop().time() + 10)
    for interaction_id in (1, 2, 3):
        interaction = FakeInteraction(3)
        interaction.id = interaction_id
        await view.decide(interaction.interaction(), True)
    assert not views.was_handled(1)
    assert views.was_handled(2)
    assert views.was_handled(3)
    view.finish(ApprovalResult("denied"), "取り消し")


@pytest.mark.parametrize("char", ["\u3164", "\U000e0100"], ids=["bmp", "supplementary"])
async def test_attachment_names_full_of_invisible_characters_still_ask(char: str) -> None:
    files = tuple(ApprovalFile(f"{char * 86}.txt", b"x") for _ in range(10))
    destination = FakeDestination()
    task = start(destination, request(files=files))
    _, view = await destination.buttons()
    caption = destination.messages[0]
    assert discord_length(caption.content) <= 2000
    assert len(caption.files) == 10
    lines = caption.content.splitlines()[2:]
    assert len(lines) == 10
    for line in lines:
        # 見えない文字は、見える形のまま。省略は明示する
        assert char not in line
        assert "文字を省略" in line
        assert line.endswith(".txt`")
    await click(view, 2)
    assert (await task).decision == "approved"
