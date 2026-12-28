from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from tests.fakes.backend import DEFAULT_CAPABILITIES, FakeBackend
from tsumugi.core.hub import (
    AgentBackend,
    ApprovalMode,
    BackendError,
    BackendEvent,
    Capabilities,
    PendingPrompt,
    PromptNotOpenError,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
)


async def test_protocol_conformance_and_defaults() -> None:
    backend: AgentBackend = FakeBackend()
    assert backend.name == "fake"
    caps = await backend.capabilities()
    assert caps == DEFAULT_CAPABILITIES
    assert caps.approval == "relay"
    assert caps.question is True
    assert caps.interrupt is True
    assert caps.stop is True
    assert caps.resume is True
    assert caps.log is True
    assert caps.event_stream is True


async def test_custom_name_and_capabilities() -> None:
    custom_caps = Capabilities(
        approval="deny_only",
        question=False,
        interrupt=True,
        stop=True,
        resume=False,
        log=True,
        event_stream=False,
    )
    backend = FakeBackend(name="orca", capabilities=custom_caps)
    assert backend.name == "orca"
    assert await backend.capabilities() == custom_caps


def test_dataclasses_are_frozen() -> None:
    ref = SessionRef(backend="fake", external_id="s1")
    prompt = PendingPrompt(prompt_id="p1", kind="question", text="q")
    event = BackendEvent(cursor="c1", state="running")
    with pytest.raises(FrozenInstanceError):
        ref.backend = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        prompt.text = "x"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        event.state = "idle"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        DEFAULT_CAPABILITIES.log = False  # type: ignore[misc]


async def test_records_called_operations() -> None:
    backend = FakeBackend()
    await backend.capabilities()
    ref = await backend.start(
        workspace_key="tsumugi",
        agent="coder",
        instruction="テストを実行して",
        request_id="req-1",
    )
    await backend.send(ref, "続けて", request_id="req-2")
    backend.add_event(
        ref,
        "waiting_input",
        prompt=PendingPrompt(prompt_id="q-1", kind="question", text="どれ?"),
    )
    await backend.answer(ref, "q-1", "A")
    backend.add_event(
        ref,
        "waiting_approval",
        prompt=PendingPrompt(prompt_id="a-1", kind="approval", text="実行してよい?"),
    )
    await backend.decide(ref, "a-1", allow=True)
    await backend.interrupt(ref)
    await backend.status(ref)
    _ = [ev async for ev in backend.events(ref, after=None)]
    await backend.read_log(ref, limit=10)
    await backend.stop(ref)
    resumed_ref = await backend.resume(ref, request_id="req-3")

    assert resumed_ref.backend == "fake"
    assert backend.called_ops() == [
        "capabilities",
        "start",
        "send",
        "answer",
        "decide",
        "interrupt",
        "status",
        "events",
        "read_log",
        "stop",
        "resume",
    ]
    assert backend.calls[1].args == {
        "workspace_key": "tsumugi",
        "agent": "coder",
        "instruction": "テストを実行して",
        "request_id": "req-1",
    }
    assert backend.calls[2].args == {"ref": ref, "text": "続けて", "request_id": "req-2"}


async def test_events_cursors_and_status() -> None:
    backend = FakeBackend()
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    initial = await backend.status(ref)
    assert initial.state == "starting"
    assert [ev async for ev in backend.events(ref, after=None)] == []
    assert [ev async for ev in backend.events(ref, after=initial.cursor)] == []

    prompt = PendingPrompt(
        prompt_id="p-1",
        kind="question",
        text="選択してください",
        choices=("A", "B"),
        complete=True,
    )
    ev1 = backend.add_event(ref, "running", message="作業開始")
    ev2 = backend.add_event(ref, "waiting_input", message="質問", prompt=prompt)
    ev3 = backend.add_event(ref, "idle", message="完了")

    assert initial.cursor < ev1.cursor < ev2.cursor < ev3.cursor
    assert await backend.status(ref) == ev3

    assert [ev async for ev in backend.events(ref, after=None)] == [ev1, ev2, ev3]
    assert [ev async for ev in backend.events(ref, after=initial.cursor)] == [ev1, ev2, ev3]
    assert [ev async for ev in backend.events(ref, after=ev1.cursor)] == [ev2, ev3]
    assert [ev async for ev in backend.events(ref, after=ev2.cursor)] == [ev3]
    assert [ev async for ev in backend.events(ref, after=ev3.cursor)] == []


async def test_events_unknown_cursor_raises_backend_error() -> None:
    backend = FakeBackend()
    ref1 = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="1",
        request_id="r1",
    )
    ref2 = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="2",
        request_id="r2",
    )
    other_ev = backend.add_event(ref2, "running")

    with pytest.raises(BackendError):
        _ = [ev async for ev in backend.events(ref1, after="unknown-cursor")]

    # 別セッションの cursor も ref1 にとっては未知
    with pytest.raises(BackendError):
        _ = [ev async for ev in backend.events(ref1, after=other_ev.cursor)]


async def test_events_returns_snapshot_and_finishes() -> None:
    backend = FakeBackend()
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    ev1 = backend.add_event(ref, "running", message="1")
    seen: list[BackendEvent] = []
    async for ev in backend.events(ref, after=None):
        seen.append(ev)
        if len(seen) == 1:
            backend.add_event(ref, "idle", message="後から追加")
    assert seen == [ev1]


@pytest.mark.parametrize("approval_mode", ["none", "internal"])
async def test_unsupported_operations_raise(approval_mode: ApprovalMode) -> None:
    caps = Capabilities(
        approval=approval_mode,
        question=False,
        interrupt=False,
        stop=False,
        resume=False,
        log=False,
        event_stream=False,
    )
    backend = FakeBackend(capabilities=caps)
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    backend.add_event(
        ref,
        "waiting_input",
        prompt=PendingPrompt(prompt_id="q1", kind="question", text="q"),
    )
    backend.add_event(
        ref,
        "waiting_approval",
        prompt=PendingPrompt(prompt_id="a1", kind="approval", text="a"),
    )

    with pytest.raises(UnsupportedOperationError):
        await backend.answer(ref, "q1", "ans")
    with pytest.raises(UnsupportedOperationError):
        await backend.decide(ref, "a1", allow=False)
    with pytest.raises(UnsupportedOperationError):
        await backend.interrupt(ref)
    with pytest.raises(UnsupportedOperationError):
        await backend.stop(ref)
    with pytest.raises(UnsupportedOperationError):
        await backend.resume(ref, request_id="r2")
    with pytest.raises(UnsupportedOperationError):
        await backend.read_log(ref, limit=10)
    with pytest.raises(UnsupportedOperationError):
        _ = [ev async for ev in backend.events(ref, after=None)]


async def test_unknown_session_ref_raises() -> None:
    backend = FakeBackend(name="orca")
    valid_ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    missing_id = SessionRef(backend="orca", external_id="no-such-session")
    wrong_backend = SessionRef(backend="other", external_id=valid_ref.external_id)

    for bad_ref in (missing_id, wrong_backend):
        with pytest.raises(UnknownSessionError):
            await backend.send(bad_ref, "hi", request_id="s1")
        with pytest.raises(UnknownSessionError):
            await backend.answer(bad_ref, "p1", "ans")
        with pytest.raises(UnknownSessionError):
            await backend.decide(bad_ref, "p1", allow=False)
        with pytest.raises(UnknownSessionError):
            await backend.interrupt(bad_ref)
        with pytest.raises(UnknownSessionError):
            await backend.stop(bad_ref)
        with pytest.raises(UnknownSessionError):
            await backend.resume(bad_ref, request_id="res1")
        with pytest.raises(UnknownSessionError):
            await backend.status(bad_ref)
        with pytest.raises(UnknownSessionError):
            _ = [ev async for ev in backend.events(bad_ref, after=None)]
        with pytest.raises(UnknownSessionError):
            await backend.read_log(bad_ref, limit=10)


async def test_answer_and_decide_prompt_lifecycle() -> None:
    backend = FakeBackend()
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )

    # 未知の prompt_id
    with pytest.raises(PromptNotOpenError):
        await backend.answer(ref, "missing", "x")
    with pytest.raises(PromptNotOpenError):
        await backend.decide(ref, "missing", allow=True)

    backend.add_event(
        ref,
        "waiting_input",
        prompt=PendingPrompt(prompt_id="q-1", kind="question", text="質問"),
    )
    backend.add_event(
        ref,
        "waiting_approval",
        prompt=PendingPrompt(prompt_id="a-1", kind="approval", text="承認"),
    )

    # kind が違う呼び出しは PromptNotOpenError になり、元のプロンプトは閉じない
    with pytest.raises(PromptNotOpenError):
        await backend.decide(ref, "q-1", allow=True)
    with pytest.raises(PromptNotOpenError):
        await backend.answer(ref, "a-1", "yes")

    # 正しい kind で 1 回だけ成功する
    await backend.answer(ref, "q-1", "選択肢A")
    await backend.decide(ref, "a-1", allow=True)
    assert backend.answers == [(ref, "q-1", "選択肢A")]
    assert backend.decisions == [(ref, "a-1", True)]

    # 2 回目はすでに閉じているので PromptNotOpenError
    with pytest.raises(PromptNotOpenError):
        await backend.answer(ref, "q-1", "選択肢B")
    with pytest.raises(PromptNotOpenError):
        await backend.decide(ref, "a-1", allow=False)


async def test_deny_only_rejects_allow_and_keeps_prompt_open() -> None:
    caps = Capabilities(
        approval="deny_only",
        question=True,
        interrupt=True,
        stop=True,
        resume=True,
        log=True,
        event_stream=True,
    )
    backend = FakeBackend(capabilities=caps)
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    backend.add_event(
        ref,
        "waiting_approval",
        prompt=PendingPrompt(prompt_id="a-1", kind="approval", text="コマンド実行"),
    )

    with pytest.raises(BackendError):
        await backend.decide(ref, "a-1", allow=True)
    assert backend.decisions == []

    # prompt は開いたままなので、続けて allow=False(拒否)できる
    await backend.decide(ref, "a-1", allow=False)
    assert backend.decisions == [(ref, "a-1", False)]

    # 拒否で閉じた後は 2 回目を受け付けない
    with pytest.raises(PromptNotOpenError):
        await backend.decide(ref, "a-1", allow=False)


async def test_request_id_idempotency_per_operation_kind() -> None:
    backend = FakeBackend()

    # start: 同じ request_id は最初の SessionRef を返し二重作成しない
    ref1 = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="最初",
        request_id="same-id",
    )
    ref1_dup = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="再送",
        request_id="same-id",
    )
    ref2 = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="別セッション",
        request_id="other-id",
    )
    assert ref1_dup == ref1
    assert ref2 != ref1

    # send: 操作の種類が違えば "same-id" でも実行されるが、send 同士の再送は二重実行しない
    await backend.send(ref1, "1 通目", request_id="same-id")
    await backend.send(ref1, "1 通目(再送)", request_id="same-id")
    await backend.send(ref1, "2 通目", request_id="other-id")
    assert backend.sent == [(ref1, "1 通目"), (ref1, "2 通目")]

    # resume: start/send とは別の ID 空間で実行され、resume 同士の再送は最初の SessionRef を返す
    resumed1 = await backend.resume(ref1, request_id="same-id")
    resumed1_dup = await backend.resume(ref1, request_id="same-id")
    resumed2 = await backend.resume(ref1, request_id="other-id")
    assert resumed1 != ref1
    assert resumed1_dup == resumed1
    assert resumed2 != resumed1
    assert len(backend.resumed) == 2


async def test_read_log_tail_limit() -> None:
    backend = FakeBackend()
    ref = await backend.start(
        workspace_key="tsumugi",
        agent=None,
        instruction="開始",
        request_id="r1",
    )
    assert await backend.read_log(ref, limit=10) == ""

    backend.append_log(ref, "あいうえお")
    backend.append_log(ref, "12345")

    assert await backend.read_log(ref, limit=-5) == ""
    assert await backend.read_log(ref, limit=0) == ""
    assert await backend.read_log(ref, limit=1) == "5"
    assert await backend.read_log(ref, limit=4) == "2345"
    assert await backend.read_log(ref, limit=6) == "お12345"
    assert await backend.read_log(ref, limit=10) == "あいうえお12345"
    assert await backend.read_log(ref, limit=100) == "あいうえお12345"
