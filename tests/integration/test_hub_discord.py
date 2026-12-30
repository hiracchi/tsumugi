"""Discord から Agent Hub を使う結合テスト(`FakeAdapter` と `FakeBackend`)。"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CAROL, CHANNEL, STRANGER
from tests.fakes.adapter import PendingApproval
from tests.fakes.backend import DEFAULT_CAPABILITIES, FakeBackend
from tests.integration.harness import Factory, Harness
from tsumugi.core.dispatcher import MAX_PROMPT_CHARS
from tsumugi.core.hub import (
    MAX_INSTRUCTION_CHARS,
    BackendError,
    BackendOfflineError,
    OutcomeUnknownError,
    PendingPrompt,
    SessionRef,
)
from tsumugi.core.types import Attachment

INSTRUCTION = "MARKER-START テストを実行して"
DISCORD_TOKEN_SHAPE = "M" + "a" * 24 + "." + "b" * 6 + "." + "c" * 30


def hub_config(raw: dict[str, Any]) -> None:
    raw["hub"] = {
        "enabled": True,
        "bridge": {"socket": "/run/tsumugi-hub/bridge.sock", "token_env": "T_HUB"},
        "workspaces": ["tsumugi", "docs"],
    }
    raw["auth"]["deny_response"] = "reply"


class Hub:
    def __init__(self, harness: Harness, backend: FakeBackend) -> None:
        self.h = harness
        self.backend = backend

    @property
    def entry(self) -> Any:
        return self.h.core.hub

    async def settle(self) -> None:
        async with asyncio.timeout(10):
            await self.entry.ready.wait()
            await self.entry.drain()

    async def poll(self) -> None:
        await self.entry._service.poll_once()
        await self.settle()

    async def agent(self, principal: str = ALICE, text: str = "", **args: Any) -> None:
        await self.h.send(principal, text, command="agent", args=args)
        await self.settle()

    async def start(self, text: str = INSTRUCTION, workspace: str = "tsumugi") -> str:
        """承認して開始し、スレッドの ID を返す。"""
        self.h.on_approval(ALICE)
        await self.agent(text=text, action="start", workspace=workspace)
        self.h.adapter.on_request = None
        return f"{900 + len(self.h.adapter.threads)}"

    async def post(self, thread: str, text: str, principal: str = ALICE, **kw: Any) -> None:
        await self.h.send(principal, text, command=None, thread_id=thread, **kw)
        await self.settle()

    async def external_id(self, thread: str) -> str:
        rows = await self.h.rows("SELECT external_id FROM hub_sessions WHERE thread_id = ?", thread)
        return str(rows[0][0])

    async def emit(self, thread: str, state: Any, **kw: Any) -> None:
        self.backend.add_event(SessionRef("orca", await self.external_id(thread)), state, **kw)
        await self.poll()

    def texts(self, channel: str) -> list[str]:
        return [t for c, t in self.h.adapter.sent if c == channel]

    def ops(self, name: str) -> int:
        return self.backend.called_ops().count(name)

    def llm_calls(self) -> int:
        return len(self.h.local_llm.calls) + len(self.h.cloud_llm.calls)

    async def open_count(self) -> int:
        rows = await self.h.rows("SELECT COUNT(*) FROM hub_sessions WHERE is_open = 1")
        return int(rows[0][0])


HubFactory = Callable[..., Awaitable[Hub]]


@pytest.fixture
def make_hub(make: Factory) -> HubFactory:
    async def factory(
        backend: FakeBackend | None = None,
        change: Callable[[dict[str, Any]], None] = hub_config,
    ) -> Hub:
        backend = backend or FakeBackend(name="orca")
        harness = await make("personal", change=change, hub_backends={"orca": backend})
        hub = Hub(harness, backend)
        await hub.settle()
        return hub

    return factory


@pytest.fixture
async def hub(make_hub: HubFactory) -> Hub:
    return await make_hub()


# ---- 通しの流れ ----


async def test_start_to_close(hub: Hub) -> None:
    assert hub.h.adapter.agent_workspaces == ["tsumugi", "docs"]

    async def check(pending: PendingApproval) -> None:
        assert hub.h.adapter.threads == []  # 承認の前にスレッドを作らない
        assert hub.ops("start") == 0
        assert INSTRUCTION in pending.request.summary
        pending.click(ALICE)

    hub.h.adapter.on_request = check
    await hub.agent(text=INSTRUCTION, action="start", workspace="tsumugi")
    hub.h.adapter.on_request = None
    assert hub.h.adapter.threads == [(CHANNEL, "agent: tsumugi")]
    thread = "901"
    assert "開始しました" in hub.texts(thread)[0]
    assert hub.texts(CHANNEL)[-1] == f"開始しました: <#{thread}>"

    await hub.emit(thread, "running")
    await hub.emit(thread, "idle", message="テストは成功しました")
    assert hub.texts(thread)[-2:] == [
        "テストは成功しました",
        "完了しました。続きの指示は、このスレッドに投稿してください。",
    ]

    await hub.post(thread, "MARKER-NEXT 次を実行して")
    assert hub.backend.sent[-1][1] == "MARKER-NEXT 次を実行して"
    assert hub.h.adapter.reactions == [(thread, f"m{hub.h._count}", "👀")]
    await hub.emit(thread, "idle", message="次も完了")
    assert hub.texts(thread)[-2:] == [
        "次も完了",
        "完了しました。続きの指示は、このスレッドに投稿してください。",
    ]

    await hub.h.send(ALICE, "", command="agent", args={"action": "status"}, thread_id=thread)
    await hub.settle()
    assert "tsumugi 指示待ち" in hub.texts(thread)[-1]

    await hub.h.send(ALICE, "", command="agent", args={"action": "stop"}, thread_id=thread)
    await hub.settle()
    assert hub.ops("stop") == 1

    hub.h.on_approval(ALICE)
    await hub.h.send(ALICE, "", command="agent", args={"action": "resume"}, thread_id=thread)
    await hub.settle()
    assert hub.ops("resume") == 1
    assert "再開しました。" in hub.texts(thread)

    await hub.h.send(ALICE, "", command="agent", args={"action": "close"}, thread_id=thread)
    await hub.settle()
    assert await hub.open_count() == 0
    assert hub.llm_calls() == 0
    assert await hub.h.core.audit.verify()


async def test_restart_continues_in_the_same_thread(make_hub: HubFactory) -> None:
    backend = FakeBackend(name="orca")
    first = await make_hub(backend)
    thread = await first.start()
    await first.emit(thread, "running")
    external = await first.external_id(thread)
    await first.h.core.stop()
    assert backend.called_ops().count("stop") == 0  # 終了で外部の作業は止めない
    backend.add_event(SessionRef("orca", external), "idle", message="停止中に終わりました")

    second = await make_hub(backend)
    assert second.texts(thread)[-2:] == [
        "停止中に終わりました",
        "完了しました。続きの指示は、このスレッドに投稿してください。",
    ]
    await second.post(thread, "再起動の後の指示")
    assert backend.sent[-1][1] == "再起動の後の指示"
    assert second.llm_calls() == 0


async def test_restart_does_not_repeat_the_last_notice(make_hub: HubFactory) -> None:
    backend = FakeBackend(name="orca")
    first = await make_hub(backend)
    thread = await first.start()
    await first.emit(thread, "idle", message="完了")
    await first.h.core.stop()

    second = await make_hub(backend)
    assert second.texts(thread) == []


# ---- admin 以外 ----


@pytest.mark.parametrize("action", ["start", "status", "stop", "resume", "close"])
async def test_member_cannot_use_commands(hub: Hub, action: str) -> None:
    thread = await hub.start()
    calls = list(hub.backend.calls)
    hub.h.on_approval(BOB)
    await hub.h.send(
        BOB,
        "x",
        command="agent",
        args={"action": action, "workspace": "tsumugi", "abandon": True},
        thread_id=thread,
    )
    await hub.settle()
    assert hub.backend.calls == calls
    assert len(hub.h.adapter.threads) == 1
    assert await hub.open_count() == 1
    assert "admin" in hub.texts(thread)[-1]
    assert ("hub_access_denied", "denied") in await hub.h.events()


async def test_stranger_cannot_use_commands_or_threads(hub: Hub) -> None:
    thread = await hub.start()
    calls = list(hub.backend.calls)
    sent = len(hub.h.adapter.sent)
    await hub.h.send(STRANGER, "", command="agent", args={"action": "status"})
    await hub.post(thread, "侵入", principal=STRANGER)
    assert hub.backend.calls == calls
    # 許可していない人への応答は、今までどおり(この設定では定型の文を返す)
    assert [t for _, t in hub.h.adapter.sent[sent:]] == ["この操作は利用できません"] * 2
    assert hub.llm_calls() == 0


async def test_member_post_in_thread_goes_nowhere(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "idle")
    await hub.post(thread, "member の指示", principal=BOB)
    await hub.h.send(BOB, "member の /tg ai", thread_id=thread)
    await hub.settle()
    assert hub.ops("send") == 0
    assert hub.llm_calls() == 0
    assert hub.h.adapter.reactions == []
    assert "admin" in hub.texts(thread)[-1]


async def test_other_channels_and_normal_messages_still_use_the_llm(hub: Hub) -> None:
    await hub.start()
    await hub.h.ask(BOB, "普通の会話", command=None)
    await hub.h.ask(BOB, "ほかのスレッド", command=None, thread_id="555")
    assert hub.llm_calls() == 2


async def test_refusals_are_silent_by_default(make_hub: HubFactory) -> None:
    def silent(raw: dict[str, Any]) -> None:
        hub_config(raw)
        raw["auth"]["deny_response"] = "silent"

    hub = await make_hub(change=silent)
    thread = await hub.start()
    sent = len(hub.h.adapter.sent)
    await hub.post(thread, "member の指示", principal=BOB)
    await hub.h.send(BOB, "", command="agent", args={"action": "status"})
    await hub.settle()
    assert len(hub.h.adapter.sent) == sent
    assert hub.ops("send") == 0
    assert hub.llm_calls() == 0
    assert (await hub.h.events()).count(("hub_access_denied", "denied")) == 2


async def test_stop_and_close_from_the_channel_are_shown_in_the_thread(hub: Hub) -> None:
    thread = await hub.start()
    session_id = (await hub.h.rows("SELECT id FROM hub_sessions"))[0][0]
    await hub.agent(action="stop", session_id=session_id)
    assert hub.texts(thread)[-1] == "停止しました。"
    assert hub.texts(CHANNEL)[-1] == f"停止しました。 (<#{thread}>)"
    await hub.agent(action="close", session_id=session_id)
    assert hub.texts(thread)[-1] == "閉じました。"


# ---- 閉じた、失敗したスレッド ----


async def test_closed_thread_never_reaches_the_llm(hub: Hub) -> None:
    thread = await hub.start()
    await hub.h.send(ALICE, "", command="agent", args={"action": "close"}, thread_id=thread)
    await hub.settle()
    await hub.post(thread, "閉じた後の指示")
    assert hub.ops("send") == 0
    assert hub.llm_calls() == 0
    assert "閉じています" in hub.texts(thread)[-1]


@pytest.mark.parametrize(
    ("error", "expected", "open_after"),
    [
        (BackendError("MARKER-EXTERNAL-ERROR"), "外部の接続先で失敗しました", 0),
        (OutcomeUnknownError("MARKER-EXTERNAL-ERROR"), "結果が分かりません", 1),
    ],
)
async def test_start_failure_keeps_the_thread_and_says_so(
    hub: Hub, error: Exception, expected: str, open_after: int
) -> None:
    hub.backend.fail_next("start", error)
    thread = await hub.start()
    assert hub.h.adapter.threads == [(CHANNEL, "agent: tsumugi")]
    assert "開始に失敗しました" in hub.texts(thread)[-1]
    assert expected in hub.texts(thread)[-1]
    assert not any("MARKER-EXTERNAL" in t for _, t in hub.h.adapter.sent)
    assert await hub.open_count() == open_after
    await hub.post(thread, "失敗したスレッドへの投稿")
    assert hub.llm_calls() == 0
    assert hub.ops("send") == 0


@pytest.mark.parametrize(
    ("error", "expected", "guess"),
    [
        (BackendError("MARKER", reason="trust_prompt"), "信頼の確認が出ている可能性", True),
        (BackendError("MARKER", reason="not_ready"), "準備ができませんでした", False),
        (BackendError("MARKER", reason="not_submitted"), "受け取られたことを確認できません", False),
        (BackendError("MARKER", reason="input_mismatch"), "違う形で受け取られました", False),
        (BackendError("MARKER", reason="terminal_create_failed"), "端末を作れません", False),
        (BackendError("MARKER", reason="terminal_missing"), "端末が見つかりません", False),
        (BackendOfflineError("MARKER", reason="orca_unavailable"), "Orca を呼び出せません", False),
        (OutcomeUnknownError("MARKER", reason="orca_unclear"), "応答を確認できません", False),
        (BackendError("MARKER", reason="not_idle"), "指示待ちではありません", False),
        (BackendError("MARKER", reason="session_limit"), "上限に達しています", False),
        (BackendError("MARKER", reason="unknown_workspace"), "設定されていません", False),
        (BackendError("MARKER", reason="rate_limited"), "要求が多すぎます", False),
        (BackendOfflineError("MARKER", reason="unauthorized"), "認証に失敗しました", False),
        (BackendOfflineError("MARKER", reason="busy"), "混み合っています", False),
    ],
)
async def test_failure_reason_is_explained(
    hub: Hub, error: BackendError, expected: str, guess: bool
) -> None:
    hub.backend.fail_next("start", error)
    thread = await hub.start()
    message = hub.texts(thread)[-1]
    assert expected in message
    assert ("信頼の確認" in message) is guess
    assert ("結果が分かりません" in message) is isinstance(error, OutcomeUnknownError)
    assert "MARKER" not in message


async def test_long_reply_is_attached_as_received(hub: Hub) -> None:
    thread = await hub.start()
    message = "tsumugi/a.py と ~/memo\n" * 200
    await hub.emit(thread, "idle", message=message)
    assert hub.h.adapter.files == [(thread, "reply.md", message.encode("utf-8"))]


async def test_denied_start_creates_no_thread(hub: Hub) -> None:
    hub.h.on_approval(ALICE, approve=False)
    await hub.agent(text=INSTRUCTION, action="start", workspace="tsumugi")
    assert hub.h.adapter.threads == []
    assert hub.ops("start") == 0
    assert "承認されなかった" in hub.texts(CHANNEL)[-1]


async def test_thread_creation_failure_starts_nothing(hub: Hub) -> None:
    hub.h.adapter.thread_error = RuntimeError("no permission")
    await hub.start()
    assert hub.ops("start") == 0
    assert await hub.open_count() == 0
    assert "失敗" in hub.texts(CHANNEL)[-1]


async def test_approval_does_not_block_the_command(hub: Hub) -> None:
    await hub.h.send(
        ALICE, INSTRUCTION, command="agent", args={"action": "start", "workspace": "docs"}
    )
    pending = await hub.h.adapter.next_request()
    pending.click(CAROL)
    await hub.settle()
    assert hub.ops("start") == 1


async def test_stopping_while_waiting_for_approval(hub: Hub) -> None:
    await hub.h.send(
        ALICE, INSTRUCTION, command="agent", args={"action": "start", "workspace": "docs"}
    )
    await hub.h.adapter.next_request()
    await hub.h.core.stop()
    assert hub.ops("start") == 0


# ---- 承認前に断るもの、入力の上限 ----


async def test_refusals_before_approval_are_audited(hub: Hub) -> None:
    await hub.agent(text="x", action="start", workspace="unlisted")
    await hub.agent(text="x" * (MAX_INSTRUCTION_CHARS + 1), action="start", workspace="tsumugi")
    assert hub.h.adapter.requests == []
    assert hub.backend.calls == []
    assert (await hub.h.events()).count(("hub_session_started", "rejected")) == 2
    assert "32000 文字まで" in hub.texts(CHANNEL)[-1]
    await hub.start()
    await hub.start()
    await hub.agent(text="3 件目", action="start", workspace="tsumugi")
    assert "上限" in hub.texts(CHANNEL)[-1]
    assert (await hub.h.events()).count(("hub_session_started", "rejected")) == 3


def test_instruction_limit_matches_the_conversation_limit() -> None:
    assert MAX_INSTRUCTION_CHARS == MAX_PROMPT_CHARS


async def test_too_long_thread_post_is_not_sent(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "idle")
    await hub.post(thread, "x" * (MAX_INSTRUCTION_CHARS + 1))
    assert hub.ops("send") == 0
    assert hub.h.adapter.reactions == []


async def test_attachment_is_refused(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "idle")

    async def fetch() -> bytes:
        raise AssertionError("添付は読まない")

    await hub.post(thread, "これを見て", attachments=[Attachment("a.txt", 1, "text/plain", fetch)])
    assert hub.ops("send") == 0
    assert "添付" in hub.texts(thread)[-1]


async def test_no_instruction_if_the_acknowledgement_fails(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "idle")
    hub.h.adapter.react_error = RuntimeError("no permission")
    await hub.post(thread, "指示")
    assert hub.ops("send") == 0
    assert ("hub_instruction", "not_executed") in await hub.h.events()


async def test_slash_ai_in_hub_thread_is_an_instruction(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "idle")
    await hub.h.send(ALICE, "コマンドから指示", thread_id=thread)
    await hub.settle()
    assert hub.backend.sent[-1][1] == "コマンドから指示"
    assert hub.texts(thread)[-1] == "受け付けました"
    assert hub.llm_calls() == 0


async def test_post_while_running_is_not_sent(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "running")
    await hub.post(thread, "割り込み")
    assert hub.ops("send") == 0
    assert "idle のときだけ" in hub.texts(thread)[-1]


# ---- 状態の知らせと、敵意のある出力 ----


@pytest.mark.parametrize(
    ("state", "kind", "expected"),
    [
        ("waiting_approval", "approval", "承認待ちです。Orca の画面"),
        ("waiting_input", "question", "Orca の画面で答えてください"),
    ],
)
async def test_waiting_is_announced_without_buttons(
    hub: Hub, state: str, kind: Any, expected: str
) -> None:
    thread = await hub.start()
    requests = len(hub.h.adapter.requests)
    prompt = PendingPrompt("p1", kind, "MARKER-PROMPT 削除してよい?", ("yes", "no"))
    await hub.emit(thread, state, prompt=prompt)
    assert expected in hub.texts(thread)[-1]
    assert len(hub.h.adapter.requests) == requests
    assert not any("MARKER-PROMPT" in t for _, t in hub.h.adapter.sent)
    assert hub.ops("answer") == 0
    assert hub.ops("decide") == 0


async def test_failed_is_announced_once(hub: Hub) -> None:
    thread = await hub.start()
    await hub.emit(thread, "failed")
    await hub.emit(thread, "failed")
    assert sum("失敗しました" in t for t in hub.texts(thread)) == 1


async def test_rejected_approval_announces_once_without_completion_notice(
    make_hub: HubFactory,
) -> None:
    backend = FakeBackend(name="orca")
    hub = await make_hub(backend)
    thread = await hub.start()
    prompt = PendingPrompt("p1", "approval", "Edit")
    await hub.emit(thread, "waiting_approval", prompt=prompt)
    await hub.emit(thread, "idle", note="rejected")
    await hub.poll()
    expected = (
        "承認されなかったので、作業を止めて次の指示を待っています。"
        "続きはこのスレッドに投稿してください。"
    )
    posted = hub.texts(thread)
    assert posted[-1] == expected
    assert posted.count(expected) == 1
    assert not any("完了しました" in t for t in posted)

    await hub.h.core.stop()
    restarted = await make_hub(backend)
    assert restarted.texts(thread) == []
    await restarted.post(thread, "別のやり方で続けて")
    assert backend.sent[-1][1] == "別のやり方で続けて"


async def test_hostile_output_is_neutralized(hub: Hub) -> None:
    thread = await hub.start()
    hostile = (
        "@everyone <@0000000000000000003> /tg restart\n"
        "制御\x1b[31m文字\u202e逆順\u2063目印\u200b\n"
        f"token={DISCORD_TOKEN_SHAPE}"
    )
    calls = list(hub.backend.calls)
    await hub.emit(thread, "idle", message=hostile)
    posted = hub.texts(thread)[-2]
    assert DISCORD_TOKEN_SHAPE not in posted
    assert "[MASKED]" in posted
    for raw in ("\x1b", "\u202e", "\u2063", "\u200b"):
        assert raw not in posted
    assert "\\u001b" in posted
    # 投稿は Adapter 経由で、命令としては解釈しない
    assert "/tg restart" in posted
    assert not hub.h.core.restart_requested
    assert hub.llm_calls() == 0
    assert [c.op for c in hub.backend.calls[len(calls) :] if c.op in ("send", "start")] == []
    # 本文ログは、既存の規則のとおり全文
    rows = await hub.h.core.bodylog._store.fetchall(
        "SELECT content FROM body_records WHERE kind = 'reply'"
    )
    assert rows[-1]["content"] == hostile


async def test_long_output_is_attached_and_capped(hub: Hub) -> None:
    thread = await hub.start()
    long = f"token={DISCORD_TOKEN_SHAPE}\n" + "長" * 300_000
    await hub.emit(thread, "idle", message=long)
    channel, name, data = hub.h.adapter.files[-1]
    assert (channel, name) == (thread, "reply.md")
    text = data.decode("utf-8")
    assert DISCORD_TOKEN_SHAPE not in text
    assert len(text) < 201_000
    assert text.endswith("…(長いため、以降を省略しました)")


async def test_posting_failure_does_not_stop_the_hub(hub: Hub) -> None:
    thread = await hub.start()
    hub.h.adapter.send_error = RuntimeError("discord down")
    await hub.emit(thread, "idle", message="届かない返事")
    hub.h.adapter.send_error = None
    await hub.emit(thread, "running")
    await hub.emit(thread, "idle", message="届く返事")
    assert "届く返事" in hub.texts(thread)
    assert "届かない返事" not in hub.texts(thread)


async def test_command_failure_to_post_is_contained(hub: Hub) -> None:
    await hub.start()
    hub.h.adapter.send_error = RuntimeError("discord down")
    await hub.agent(action="status")
    hub.h.adapter.send_error = None
    await hub.agent(action="status")
    assert "tsumugi" in hub.texts(CHANNEL)[-1]


# ---- 閉じられないセッション ----


async def break_backend(hub: Hub, how: str) -> None:
    if how == "removed":
        hub.entry._service._manager._backends = {}
        return
    original = hub.backend.capabilities

    async def down() -> Any:
        await original()
        raise BackendOfflineError("down")

    hub.backend.capabilities = down  # type: ignore[method-assign]


@pytest.mark.parametrize("how", ["removed", "offline"])
async def test_close_needs_explicit_abandon_when_it_cannot_stop(hub: Hub, how: str) -> None:
    thread = await hub.start()
    await break_backend(hub, how)

    async def close(**args: Any) -> None:
        await hub.h.send(
            ALICE, "", command="agent", args={"action": "close", **args}, thread_id=thread
        )
        await hub.settle()

    await close()
    assert await hub.open_count() == 1
    assert "abandon" in hub.texts(thread)[-1]

    await close(abandon=True)
    assert await hub.open_count() == 0
    assert hub.ops("stop") == 0
    assert "動き続けているかもしれません" in hub.texts(thread)[-1]
    assert ("hub_session_stopped", "abandoned") in await hub.h.events()
    assert await hub.h.core.audit.verify()


async def test_abandon_still_stops_a_reachable_session(hub: Hub) -> None:
    thread = await hub.start()
    await hub.h.send(
        ALICE, "", command="agent", args={"action": "close", "abandon": True}, thread_id=thread
    )
    await hub.settle()
    assert hub.ops("stop") == 1
    assert hub.texts(thread)[-1] == "閉じました。"
    assert ("hub_session_stopped", "abandoned") not in await hub.h.events()


# ---- Hub の失敗と、無効のとき ----


async def test_hub_failure_does_not_stop_conversation(make_hub: HubFactory) -> None:
    class Broken(FakeBackend):
        async def capabilities(self) -> Any:
            raise RuntimeError("broken")

    hub = await make_hub(Broken(name="orca", capabilities=DEFAULT_CAPABILITIES))
    await hub.h.ask(BOB, "普通の会話", command=None)
    assert hub.llm_calls() == 1


async def test_dm_cannot_use_agent_commands(hub: Hub) -> None:
    hub.h.on_approval(ALICE)
    await hub.h.send(
        ALICE,
        INSTRUCTION,
        command="agent",
        args={"action": "start", "workspace": "tsumugi"},
        guild_id=None,
        is_dm=True,
    )
    await hub.settle()
    assert hub.backend.calls == []
    assert hub.h.adapter.threads == []


@pytest.mark.parametrize("case", ["no_section", "disabled", "no_backend"])
async def test_without_hub_nothing_changes(make: Factory, case: str) -> None:
    def change(raw: dict[str, Any]) -> None:
        if case != "no_section":
            hub_config(raw)
            raw["hub"]["enabled"] = case != "disabled"
        raw["auth"]["deny_response"] = "reply"

    backend = FakeBackend(name="orca")
    harness = await make(
        "personal",
        change=change,
        hub_backends=None if case == "no_backend" else {"orca": backend},
    )
    assert harness.core.hub is None
    assert harness.adapter.agent_workspaces is None
    # agent コマンドは、今までどおり権限のないコマンドとして扱う
    await harness.send(ALICE, "", command="agent", args={"action": "status"})
    assert harness.adapter.sent[-1][1] == "この操作は利用できません"
    # スレッドの投稿は、今までどおりローカルの LLM が受ける
    await harness.ask(ALICE, "スレッドの投稿", command=None, thread_id="901")
    assert len(harness.local_llm.calls) == 1
    assert backend.calls == []


def test_entry_never_touches_backends_or_the_manager() -> None:
    source = Path(__file__).resolve().parents[2] / "src" / "tsumugi" / "core" / "hub_entry.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not names & {"_manager", "_backends", "_repo", "AgentBackend", "SessionManager"}
