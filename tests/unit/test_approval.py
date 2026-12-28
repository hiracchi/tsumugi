from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CAROL, DAVE, STRANGER, Env
from tests.fakes.adapter import PendingApproval
from tsumugi.core.approval import canonical_arguments, describe_call, describe_targets, visible
from tsumugi.core.types import ApprovalResult, Level, ToolCall

CODE = "code-interpreter.run"  # L2
EDIT = "filesystem.edit_file"  # L3


class Slots:
    def __init__(self) -> None:
        self.log: list[str] = []

    def release_slot(self, task_id: str) -> None:
        self.log.append(f"release {task_id}")

    async def reacquire_slot(self, task_id: str) -> None:
        self.log.append(f"reacquire {task_id}")


async def approve_request(env: Env, name: str = CODE, requester: str = BOB, **args: Any) -> Any:
    args = args or ({"code": "1"} if name == CODE else {"path": "a"})
    level = Level.L2 if name == CODE else Level.L3
    context = env.context(requester)
    request = env.approvals.build_request(env.call(name, **args), level, context)
    return request, context, await env.approvals.handle(env.adapter, context, request)


async def test_eligibility(env: Env) -> None:
    eligible = env.approvals.eligible_approvers
    assert eligible(Level.L2, BOB, platform="discord", is_dm=False) == {BOB}
    assert eligible(Level.L3, BOB, platform="discord", is_dm=False) == {ALICE, CAROL}
    # lab: 自己承認不可
    assert eligible(Level.L3, ALICE, platform="discord", is_dm=False) == {CAROL}
    assert eligible(Level.L2, STRANGER, platform="discord", is_dm=False) == set()
    assert eligible(Level.L3, BOB, platform="slack", is_dm=False) == set()
    assert eligible(Level.L1, BOB, platform="discord", is_dm=False) == set()


async def test_self_approval_when_allowed(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env("personal")
    for requester in (ALICE, BOB):
        eligible = env.approvals.eligible_approvers(
            Level.L3, requester, platform="discord", is_dm=False
        )
        assert eligible == {ALICE, CAROL}


@pytest.mark.parametrize("other", [ALICE, DAVE, STRANGER])
async def test_others_cannot_press_l2(env: Env, other: str) -> None:
    async def click(pending: PendingApproval) -> None:
        assert not pending.click(other)
        pending.click(BOB, approve=False)

    env.adapter.on_request = click
    _, _, result = await approve_request(env)
    assert result.decision == "denied"


async def test_lab_admin_cannot_self_approve(env: Env) -> None:
    async def click(pending: PendingApproval) -> None:
        assert pending.eligible == {CAROL}
        assert not pending.click(ALICE)
        pending.click(CAROL)

    env.adapter.on_request = click
    _, _, result = await approve_request(env, EDIT, ALICE)
    assert result == ApprovalResult("approved", CAROL)


@pytest.mark.parametrize("approver", [ALICE, DAVE, None])
async def test_core_rejects_ineligible_answer_from_adapter(env: Env, approver: str | None) -> None:
    # Adapter に不具合があっても、core が資格を確かめる
    async def forge(pending: PendingApproval) -> None:
        pending.future.set_result(ApprovalResult("approved", approver))

    env.adapter.on_request = forge
    request, context, result = await approve_request(env)
    assert result.decision == "denied"
    assert not env.approvals.consume(
        request.approval_id, request.call, context=context, level=Level.L2
    )


async def test_grant_is_single_use(env: Env) -> None:
    env.auto_click(BOB)
    request, context, result = await approve_request(env)
    assert result.decision == "approved"
    consume = env.approvals.consume
    assert consume(request.approval_id, request.call, context=context, level=Level.L2)
    assert not consume(request.approval_id, request.call, context=context, level=Level.L2)


@pytest.mark.parametrize("change", ["args", "tool", "task", "requester", "level"])
async def test_changed_call_invalidates_grant(env: Env, change: str) -> None:
    env.auto_click(BOB)
    request, context, _ = await approve_request(env)
    call, level = request.call, Level.L2
    if change == "args":
        call = env.call(CODE, code="2")
    elif change == "tool":
        call = env.call("memory.delete_entities", code="1")
    elif change == "task":
        context = env.context(BOB, task_id="t2")
    elif change == "requester":
        context = env.context(DAVE)
    else:
        level = Level.L3
    assert not env.approvals.consume(request.approval_id, call, context=context, level=level)


async def test_mutated_request_is_rejected(env: Env) -> None:
    context = env.context()
    request = env.approvals.build_request(env.call(CODE, code="1"), Level.L2, context)
    request.call.arguments["code"] = "2"
    with pytest.raises(ValueError, match="不正"):
        await env.approvals.handle(env.adapter, context, request)
    assert env.adapter.requests == []


async def test_record_in_database(env: Env) -> None:
    env.auto_click(CAROL)
    request, _, _ = await approve_request(env, EDIT)
    row = await env.store.fetchone("SELECT * FROM approvals")
    assert row is not None
    assert (row["id"], row["requester"], row["approver"], row["decision"], row["level"]) == (
        request.approval_id,
        BOB,
        CAROL,
        "approved",
        3,
    )
    assert row["args_hash"] == request.args_hash
    assert row["decided_at"]
    assert await env.events() == [
        ("approval_requested", "pending"),
        ("approval_granted", "approved"),
    ]


async def test_timeout_is_denial(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env(timeout_sec=0.05)
    slots = Slots()
    context = env.context()
    request = env.approvals.build_request(env.call(CODE, code="1"), Level.L2, context)
    result = await env.approvals.handle(env.adapter, context, request, slots=slots)
    assert result.decision == "timeout"
    assert not env.adapter.requests[0].click(BOB)  # 期限後のクリックは無効
    assert slots.log == ["release t1", "reacquire t1"]
    assert ("approval_timeout", "timeout") in await env.events()


async def test_adapter_error_is_denial(env: Env) -> None:
    async def fail(pending: PendingApproval) -> None:
        raise RuntimeError("boom")

    env.adapter.on_request = fail
    _, _, result = await approve_request(env)
    assert result.decision == "denied"


async def test_cancel_while_waiting(env: Env) -> None:
    task = asyncio.create_task(approve_request(env))
    await env.adapter.next_request()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await env.store.fetchone("SELECT decision FROM approvals")
    assert row is not None
    assert row["decision"] == "cancelled"


async def test_max_awaiting(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env(max_awaiting=1)
    first = asyncio.create_task(approve_request(env))
    pending = await env.adapter.next_request()
    _, _, second = await approve_request(env, code="2")
    assert second.decision == "unavailable"
    assert len(env.adapter.requests) == 1
    assert env.adapter.dms == []  # 上限超過は、admin への通知の対象ではない
    pending.click(BOB)
    assert (await first)[2].decision == "approved"
    env.auto_click(BOB)
    assert (await approve_request(env, code="3"))[2].decision == "approved"


async def sole_admin_env(make_env: Callable[..., Any], **options: Any) -> Env:
    env: Env = await make_env(**options)
    env.auth._admins = {ALICE: "alice"}
    return env


async def test_no_approver_denies_and_notifies_admins(make_env: Callable[..., Any]) -> None:
    env = await sole_admin_env(make_env)
    _, _, result = await approve_request(env, EDIT, ALICE, path="a", edits=["本文の内容"])
    assert result.decision == "unavailable"
    assert env.adapter.requests == []
    [(to, text)] = env.adapter.dms
    assert to == ALICE
    assert EDIT in text
    assert ALICE in text
    assert "path=a" in text
    assert "本文の内容" not in text
    assert await env.events() == [("approval_unavailable", "no_approver")]


async def test_notifications_are_throttled(make_env: Callable[..., Any]) -> None:
    clock = [0.0]
    env = await sole_admin_env(
        make_env, monotonic=lambda: clock[0], notify_window_sec=60, notify_max_per_window=2
    )
    for path in ("a", "a", "b", "c", "d"):
        await approve_request(env, EDIT, ALICE, path=path)
    assert len(env.adapter.dms) == 2  # 同じ内容は 1 回、依頼者ごとに上限 2
    clock[0] = 61.0
    await approve_request(env, EDIT, ALICE, path="a")
    assert len(env.adapter.dms) == 3
    assert len(await env.events()) == 6  # 監査には毎回残る


async def test_dm_failure_falls_back_to_channel(env: Env) -> None:
    env.auth._admins = {ALICE: "alice"}
    env.adapter.dm_fails = {ALICE}
    await approve_request(env, EDIT, ALICE, path="secret-name")
    [(_, text)] = env.adapter.sent
    assert text.startswith("<@0000000000000000003>")
    assert "secret-name" not in text


async def test_dm_and_channel_errors_do_not_approve(env: Env) -> None:
    async def broken(principal: str, text: str) -> bool:
        raise RuntimeError("dm")

    env.auth._admins = {ALICE: "alice"}
    env.adapter.send_dm = broken  # type: ignore[method-assign]
    env.adapter.send_error = RuntimeError("send")
    _, _, result = await approve_request(env, EDIT, ALICE)
    assert result.decision == "unavailable"


@pytest.mark.parametrize("value", [{1: "a"}, b"x", float("nan"), {"a"}, (1,)])
def test_non_json_arguments_are_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="使えない"):
        canonical_arguments({"a": value})


def test_canonical_arguments_distinguish_types() -> None:
    forms = {canonical_arguments({"a": v}) for v in (1, 1.0, True, "1", [1], None)}
    assert len(forms) == 6
    assert json.loads(canonical_arguments({"a": [{"b": None}]})) == {"a": [{"b": None}]}


def test_summary() -> None:
    code = "x = 1\n" * 1000
    assert describe_call(ToolCall("code-interpreter", CODE, {"code": code})).count("x = 1") == 1000
    write = ToolCall(
        "filesystem",
        "filesystem.write_file",
        {"path": "p" * 1500, "content": "A" * 800 + "B" * 5000 + "C" * 400},
    )
    text = describe_call(write)
    assert "p" * 1500 in text
    assert "5000 文字を省略" in text
    spoof = describe_call(ToolCall("x", "x.y", {"a": "1\npath: /etc\u202e"}))
    assert "\n    path: /etc\\u202e" in spoof


async def test_cloud_notice(env: Env) -> None:
    call = env.call(CODE, code="1")
    request = env.approvals.build_request(call, Level.L2, env.context(cloud=True))
    assert request.summary.startswith("注意:")
    assert "外部" in request.summary
    assert request.full_text is None


def test_targets_first_in_both_descriptions() -> None:
    call = ToolCall(
        "filesystem", "write", {"content": "x" * 2000, "path": "/p", "url": "u", "other": "y"}
    )
    for truncate in (True, False):
        result = describe_call(call, truncate=truncate)
        assert result.startswith("path: /p\nurl: u\ncontent: ")
        assert result.endswith("\nother: y")


async def test_full_request_keeps_order_and_cloud_notice_only_in_summary(env: Env) -> None:
    call = ToolCall("filesystem", "write", {"content": "x" * 2000, "path": "/p"})
    context = env.context(cloud=True)
    req = env.approvals.build_request(call, Level.L3, context)
    assert req.summary.startswith("注意:")
    assert req.full_text is not None
    assert req.full_text.startswith("path: /p\ncontent: ")
    assert "注意:" not in req.full_text
    assert req.args_hash == env.approvals.args_hash(
        call, task_id=context.task_id, requester=context.requester
    )


@pytest.mark.parametrize(
    "code",
    [
        0x034F,
        0x115F,
        0x1160,
        0x17B4,
        0x17B5,
        0x180B,
        0x180F,
        0x2800,
        0x3164,
        0xFE00,
        0xFE0F,
        0xFFA0,
        0xE0100,
        0xE01EF,
    ],
)
def test_invisible_characters_are_escaped(code: int) -> None:
    if code <= 0xFFFF:
        expected = f"\\u{code:04x}"
    else:
        value = code - 0x10000
        expected = f"\\u{0xD800 + (value >> 10):04x}\\u{0xDC00 + (value & 0x3FF):04x}"
    assert visible(chr(code)) == expected
    assert visible("日本語😀") == "日本語😀"


@pytest.mark.parametrize("profile", ["lab", "personal"])
async def test_dm_counts_only_the_requester(make_env: Callable[..., Any], profile: str) -> None:
    env: Env = await make_env(profile)
    eligible = env.approvals.eligible_approvers
    self_approval = profile == "personal"
    assert eligible(Level.L2, BOB, platform="discord", is_dm=True) == {BOB}
    assert eligible(Level.L3, BOB, platform="discord", is_dm=True) == set()
    assert eligible(Level.L3, ALICE, platform="discord", is_dm=True) == (
        {ALICE} if self_approval else set()
    )


@pytest.mark.parametrize(
    ("profile", "requester"), [("lab", ALICE), ("lab", BOB), ("personal", BOB)]
)
async def test_l3_in_dm_without_approver_notifies_admins(
    make_env: Callable[..., Any], profile: str, requester: str
) -> None:
    env: Env = await make_env(profile)
    context = env.context(requester, is_dm=True)
    request = env.approvals.build_request(env.call(EDIT, path="a"), Level.L3, context)
    result = await env.approvals.handle(env.adapter, context, request)
    assert result.decision == "unavailable"
    assert env.adapter.requests == []  # 押せる人がいないボタンは出さない
    assert sorted(to for to, _ in env.adapter.dms) == [ALICE, CAROL]
    assert await env.events() == [("approval_unavailable", "no_approver")]


async def test_l3_in_dm_self_approval(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env("personal")
    context = env.context(ALICE, is_dm=True)
    request = env.approvals.build_request(env.call(EDIT, path="a"), Level.L3, context)

    async def click(pending: PendingApproval) -> None:
        assert pending.eligible == {ALICE}
        assert not pending.click(CAROL)
        pending.click(ALICE)

    env.adapter.on_request = click
    result = await env.approvals.handle(env.adapter, context, request)
    assert result == ApprovalResult("approved", ALICE)
    assert env.adapter.dms == []


async def test_dm_notice_failure_is_not_posted_in_requester_dm(env: Env) -> None:
    env.adapter.dm_fails = {ALICE, CAROL}
    context = env.context(BOB, is_dm=True)
    request = env.approvals.build_request(env.call(EDIT, path="a"), Level.L3, context)
    result = await env.approvals.handle(env.adapter, context, request)
    assert result.decision == "unavailable"
    assert env.adapter.sent == []


async def test_memory_search_query_is_only_hashed(env: Env) -> None:
    await env.run(env.call("memory.search_nodes", query="個人的な話題"))
    rows = await env.store.fetchall("SELECT detail_json FROM audit_events")
    assert rows
    assert all("個人的な話題" not in r["detail_json"] for r in rows)
    assert all('"arguments"' in r["detail_json"] for r in rows)
    bodies = await env.bodylog.read("t1", viewer=ALICE)
    assert "個人的な話題" in (bodies[0].content or "")


@pytest.mark.parametrize(
    "text",
    ["⚠\ufe0f 注意", "❤\ufe0f", "✔\ufe0f", "🖥\ufe0f", "©\ufe0f", "1\ufe0f\u20e3"],
)
def test_emoji_variation_selector_is_shown_as_is(text: str) -> None:
    assert visible(text) == text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a\ufe0f", "a\\ufe0f"),
        ("1\ufe0f", "1\\ufe0f"),
        ("漢\ufe0f", "漢\\ufe0f"),
        ("\u2800\ufe0f", "\\u2800\\ufe0f"),
        ("⚠\ufe0f\ufe0f", "⚠\ufe0f\\ufe0f"),
        ("⚠\ufe0e", "⚠\\ufe0e"),
    ],
)
def test_other_variation_selectors_are_still_escaped(text: str, shown: str) -> None:
    assert visible(text) == shown


def test_targets_show_every_variation_selector() -> None:
    """対象を示す引数は、見た目が同じ別の名前を区別できるようにする。"""
    call = ToolCall(
        "filesystem", "filesystem.write_file", {"path": "⚠\ufe0f", "content": "⚠\ufe0f"}
    )
    assert describe_call(call) == "path: ⚠\\ufe0f\ncontent: ⚠\ufe0f"
    assert describe_targets(call) == "path=⚠\\ufe0f"
