from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes.backend import DEFAULT_CAPABILITIES, FakeBackend
from tsumugi.core.hub import (
    BackendError,
    BackendEvent,
    BackendOfflineError,
    Capabilities,
    HubError,
    HubUpdate,
    InvalidStateError,
    OutcomeUnknownError,
    PendingPrompt,
    SessionClosedError,
    SessionInfo,
    SessionLimitError,
    SessionNotFoundError,
    SessionOfflineError,
    SessionRef,
    ThreadInUseError,
    UnknownSessionError,
    UnknownWorkspaceError,
    UnsupportedOperationError,
    WorkState,
    resolve_work_state,
)
from tsumugi.core.hub.repo import SessionRow
from tsumugi.core.hub.session import SessionManager
from tsumugi.core.store import Store


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path / "tsumugi.db") as s:
        yield s


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(name="orca")


@pytest.fixture
def manager(store: Store, backend: FakeBackend, clock: Clock) -> SessionManager:
    return SessionManager(
        store=store,
        backends={"orca": backend},
        default_backend="orca",
        workspaces=["tsumugi", "docs"],
        max_sessions=2,
        clock=clock,
        call_timeout_sec=1.0,
    )


def drain_updates(mgr: SessionManager) -> list[HubUpdate]:
    items: list[HubUpdate] = []
    while not mgr.updates.empty():
        items.append(mgr.updates.get_nowait())
    return items


def test_dataclasses_and_constructor_validation(store: Store, backend: FakeBackend) -> None:
    info = SessionInfo(
        id="s1",
        platform="discord",
        thread_id="th-1",
        backend="orca",
        external_id="session-1",
        workspace_key="tsumugi",
        state="idle",
        is_open=True,
        stop_requested=False,
        cursor="c1",
        online=True,
    )
    upd = HubUpdate(session_id="s1", state="idle", message="ok", prompt=None)
    with pytest.raises(FrozenInstanceError):
        info.state = "running"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        upd.state = "running"  # type: ignore[misc]

    with pytest.raises(ValueError, match="max_sessions"):
        SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], max_sessions=0)
    with pytest.raises(ValueError, match="call_timeout_sec"):
        SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], call_timeout_sec=0)


def test_resolve_work_state_pure_function() -> None:
    # stop_requested=False なら外部の報告どおり
    assert resolve_work_state("running", stop_requested=False, reported_state="failed") == "failed"
    assert resolve_work_state("running", stop_requested=False, reported_state="idle") == "idle"

    # stop_requested=True のとき、外部が failed か stopped なら stopped
    assert resolve_work_state("running", stop_requested=True, reported_state="failed") == "stopped"
    assert resolve_work_state("unknown", stop_requested=True, reported_state="stopped") == "stopped"
    assert resolve_work_state("unknown", stop_requested=True, reported_state="running") == "running"

    # 保存が stopped で stop_requested=True なら、後から何が届いても stopped のまま
    for late in ("starting", "running", "waiting_input", "waiting_approval", "idle", "failed"):
        assert resolve_work_state("stopped", stop_requested=True, reported_state=late) == "stopped"


async def test_fake_backend_helpers() -> None:
    fb = FakeBackend()
    with pytest.raises(ValueError, match="未知"):
        fb.fail_next("invalid_op", BackendError("x"))

    fb.fail_next("start", BackendOfflineError("down"))
    with pytest.raises(BackendOfflineError):
        await fb.start(workspace_key="w", agent=None, instruction="i", request_id="r1")

    ref = await fb.start(workspace_key="w", agent=None, instruction="i", request_id="r2")
    fb.forget(ref)
    with pytest.raises(UnknownSessionError):
        await fb.status(ref)


async def test_start_limits_concurrent_and_reopen_after_close(store: Store, clock: Clock) -> None:
    gate = asyncio.Event()
    entered = 0
    all_entered = asyncio.Event()

    class GatedBackend(FakeBackend):
        async def start(
            self,
            *,
            workspace_key: str,
            agent: str | None,
            instruction: str,
            request_id: str,
        ) -> SessionRef:
            nonlocal entered
            entered += 1
            if entered == 2:
                all_entered.set()
            await gate.wait()
            return await super().start(
                workspace_key=workspace_key,
                agent=agent,
                instruction=instruction,
                request_id=request_id,
            )

    gated = GatedBackend(name="orca")
    mgr = SessionManager(store, {"orca": gated}, "orca", ["tsumugi"], max_sessions=2, clock=clock)

    t1 = asyncio.create_task(
        mgr.start(
            platform="discord",
            thread_id="th-1",
            workspace_key="tsumugi",
            instruction="1",
            request_id="req-1",
        )
    )
    t2 = asyncio.create_task(
        mgr.start(
            platform="discord",
            thread_id="th-2",
            workspace_key="tsumugi",
            instruction="2",
            request_id="req-2",
        )
    )
    await all_entered.wait()

    # 最初の 2 件が backend.start の途中でも、3 件目は同じトランザクション検査で拒否される
    t3 = asyncio.create_task(
        mgr.start(
            platform="discord",
            thread_id="th-3",
            workspace_key="tsumugi",
            instruction="3",
            request_id="req-3",
        )
    )
    with pytest.raises(SessionLimitError):
        await t3

    gate.set()
    s1, s2 = await asyncio.gather(t1, t2)
    assert s1.external_id is not None
    assert s2.external_id is not None
    assert gated.calls[0].args["agent"] is None
    assert len(await mgr.list_open()) == 2

    # stop しただけではセッションは閉じず、枠も空かない
    await mgr.stop(s1.id)
    assert (await mgr.get(s1.id)).is_open is True
    with pytest.raises(SessionLimitError):
        await mgr.start(
            platform="discord",
            thread_id="th-4",
            workspace_key="tsumugi",
            instruction="4",
            request_id="req-4",
        )

    # close すると枠が空き、新しいセッションを開始できる(2 回目の close は何もしない)
    closed = await mgr.close(s1.id)
    assert closed.is_open is False
    assert (await mgr.close(s1.id)).is_open is False
    assert [s.id for s in await mgr.list_open()] == [s2.id]

    s4 = await mgr.start(
        platform="discord",
        thread_id="th-4",
        workspace_key="tsumugi",
        instruction="4",
        request_id="req-4b",
    )
    assert s4.is_open is True
    assert len(await mgr.list_open()) == 2


async def test_thread_duplication_and_workspace_validation(manager: SessionManager) -> None:
    with pytest.raises(UnknownWorkspaceError):
        await manager.start(
            platform="discord",
            thread_id="th-1",
            workspace_key="unlisted",
            instruction="x",
            request_id="r-ws",
        )

    with pytest.raises(SessionOfflineError):
        await manager.start(
            platform="discord",
            thread_id="th-1",
            workspace_key="tsumugi",
            instruction="x",
            request_id="r-be",
            backend="missing",
        )

    s1 = await manager.start(
        platform="discord",
        thread_id="th-1",
        workspace_key="tsumugi",
        instruction="最初",
        request_id="r1",
    )
    assert await manager.find_by_thread("discord", "th-1") == s1
    assert await manager.find_by_thread("discord", "th-none") is None

    # 同じ (platform, thread_id) は拒否される
    with pytest.raises(ThreadInUseError):
        await manager.start(
            platform="discord",
            thread_id="th-1",
            workspace_key="tsumugi",
            instruction="重複",
            request_id="r2",
        )

    # close した後でも同じスレッドには重ねて作れない(別 platform なら可)
    await manager.close(s1.id)
    with pytest.raises(ThreadInUseError):
        await manager.start(
            platform="discord",
            thread_id="th-1",
            workspace_key="tsumugi",
            instruction="閉じた後",
            request_id="r3",
        )
    s_other_platform = await manager.start(
        platform="slack",
        thread_id="th-1",
        workspace_key="tsumugi",
        instruction="別基盤",
        request_id="r4",
    )
    assert s_other_platform.platform == "slack"


async def test_start_failures_and_cancellation(
    store: Store, clock: Clock, backend: FakeBackend
) -> None:
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], max_sessions=2, clock=clock)

    # 1. 「実行されていない」失敗(BackendOfflineError と通常の BackendError): 行を削除して枠を空ける
    for idx, exc in enumerate((BackendOfflineError("offline"), BackendError("rejected"))):
        backend.fail_next("start", exc)
        with pytest.raises(type(exc)):
            await mgr.start(
                platform="discord",
                thread_id="th-clean",
                workspace_key="tsumugi",
                instruction="x",
                request_id=f"clean-{idx}",
            )
        assert await mgr.find_by_thread("discord", "th-clean") is None
        assert await mgr.list_open() == []

    # 2. 「結果が不明」の失敗(OutcomeUnknownError と TimeoutError):
    #    open のまま unknown で残る
    backend.fail_next("start", OutcomeUnknownError("maybe"))
    with pytest.raises(OutcomeUnknownError):
        await mgr.start(
            platform="discord",
            thread_id="th-u1",
            workspace_key="tsumugi",
            instruction="x",
            request_id="u1",
        )
    u1 = await mgr.find_by_thread("discord", "th-u1")
    assert u1 is not None
    assert u1.is_open is True
    assert u1.state == "unknown"
    assert u1.external_id is None

    # 3. backend.start 実行中の取り消し: CancelledError のまま送出し、open かつ unknown で残る
    started = asyncio.Event()

    class HangingStartBackend(FakeBackend):
        async def start(
            self,
            *,
            workspace_key: str,
            agent: str | None,
            instruction: str,
            request_id: str,
        ) -> SessionRef:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    hanging = HangingStartBackend(name="orca")
    mgr_hang = SessionManager(
        store, {"orca": hanging}, "orca", ["tsumugi"], max_sessions=2, clock=clock
    )
    task = asyncio.create_task(
        mgr_hang.start(
            platform="discord",
            thread_id="th-cancel",
            workspace_key="tsumugi",
            instruction="x",
            request_id="u-cancel",
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    u_cancel = await mgr_hang.find_by_thread("discord", "th-cancel")
    assert u_cancel is not None
    assert u_cancel.is_open is True
    assert u_cancel.state == "unknown"
    assert u_cancel.external_id is None
    assert len(await mgr_hang.list_open()) == 2

    # external_id が NULL の行は close で外部を呼ばずに閉じられ、枠が空く
    closed = await mgr_hang.close(u_cancel.id)
    assert closed.is_open is False
    assert len(await mgr_hang.list_open()) == 1

    # TimeoutError も OutcomeUnknownError に変換される
    backend.fail_next("start", TimeoutError("timed out"))
    with pytest.raises(OutcomeUnknownError):
        await mgr.start(
            platform="discord",
            thread_id="th-u2",
            workspace_key="tsumugi",
            instruction="x",
            request_id="u2",
        )
    u2 = await mgr.find_by_thread("discord", "th-u2")
    assert u2 is not None
    assert u2.state == "unknown"
    assert u2.is_open is True


async def test_state_transitions_and_cursor_deduplication(
    manager: SessionManager, backend: FakeBackend, store: Store
) -> None:
    s = await manager.start(
        platform="discord",
        thread_id="th-1",
        workspace_key="tsumugi",
        instruction="実装して",
        request_id="r1",
    )
    assert s.state == "starting"
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)

    q_prompt = PendingPrompt(
        prompt_id="q-1", kind="question", text="どちらにしますか?", choices=("A", "B")
    )
    a_prompt = PendingPrompt(prompt_id="a-1", kind="approval", text="コマンドを実行します")
    ev1 = backend.add_event(ref, "running", message="開始しました")
    ev2 = backend.add_event(ref, "waiting_input", message="質問です", prompt=q_prompt)
    ev3 = backend.add_event(ref, "waiting_approval", prompt=a_prompt)
    ev4 = backend.add_event(ref, "idle", message="完了しました")

    refreshed_info = await manager.refresh(s.id)
    assert refreshed_info.state == "idle"
    assert refreshed_info.cursor == ev4.cursor
    assert refreshed_info.online is True

    updates = drain_updates(manager)
    assert updates == [
        HubUpdate(s.id, "running", message="開始しました", prompt=None),
        HubUpdate(s.id, "waiting_input", message="質問です", prompt=q_prompt),
        HubUpdate(s.id, "waiting_approval", message=None, prompt=a_prompt),
        HubUpdate(s.id, "idle", message="完了しました", prompt=None),
    ]

    # もう一度 refresh しても、さらには after=None 相当で同じ cursor が返っても重複しない
    await manager.refresh(s.id)
    assert drain_updates(manager) == []

    rows = await store.fetchall(
        "SELECT cursor, state, prompt_id, prompt_kind FROM hub_events"
        " WHERE session_id = ? ORDER BY seq",
        (s.id,),
    )
    assert [tuple(r) for r in rows] == [
        (None, "starting", None, None),
        (ev1.cursor, "running", None, None),
        (ev2.cursor, "waiting_input", "q-1", "question"),
        (ev3.cursor, "waiting_approval", "a-1", "approval"),
        (ev4.cursor, "idle", None, None),
    ]


async def test_event_and_cursor_are_atomic_in_single_transaction(
    manager: SessionManager, backend: FakeBackend, store: Store
) -> None:
    s = await manager.start(
        platform="discord",
        thread_id="th-atomic",
        workspace_key="tsumugi",
        instruction="原子性テスト",
        request_id="r-atomic",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    ev = backend.add_event(ref, "idle", message="トランザクション確認")

    # hub_events への INSERT の後に行われる hub_sessions.cursor の UPDATE を失敗させる
    async with store.transaction() as conn:
        await conn.execute(
            "CREATE TEMP TRIGGER fail_cursor_update"
            " BEFORE UPDATE OF cursor ON hub_sessions"
            " BEGIN SELECT RAISE(ABORT, 'simulated cursor failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="simulated cursor failure"):
        await manager.refresh(s.id)

    # 同じトランザクションなので cursor 付きの出来事行もロールバックされ、updates にも積まれない
    event_rows = await store.fetchall(
        "SELECT cursor, state FROM hub_events WHERE session_id = ? ORDER BY seq",
        (s.id,),
    )
    assert [tuple(r) for r in event_rows] == [(None, "starting")]
    after_fail = await manager.get(s.id)
    assert after_fail.cursor is None
    assert after_fail.state == "starting"
    assert drain_updates(manager) == []

    # トリガーを外せば、欠けることなく取り込める
    async with store.transaction() as conn:
        await conn.execute("DROP TRIGGER fail_cursor_update")

    recovered = await manager.refresh(s.id)
    assert recovered.cursor == ev.cursor
    assert recovered.state == "idle"
    assert drain_updates(manager) == [
        HubUpdate(s.id, "idle", message="トランザクション確認", prompt=None)
    ]


async def test_no_body_text_is_stored_anywhere_in_db_or_logs(
    manager: SessionManager,
    backend: FakeBackend,
    store: Store,
    caplog: pytest.LogCaptureFixture,
) -> None:
    body_instruction = "BODY_MARKER_INSTRUCTION_9911"
    body_reply = "BODY_MARKER_REPLY_9922"
    body_prompt_text = "BODY_MARKER_PROMPT_TEXT_9933"
    body_choice = "BODY_MARKER_CHOICE_9944"
    body_send = "BODY_MARKER_FOLLOWUP_9955"
    body_error = "BODY_MARKER_ERROR_MSG_9966"

    s = await manager.start(
        platform="discord",
        thread_id="th-privacy",
        workspace_key="tsumugi",
        instruction=body_instruction,
        request_id="r-priv-1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)

    backend.add_event(
        ref,
        "waiting_input",
        message=body_reply,
        prompt=PendingPrompt(
            prompt_id="p-priv",
            kind="question",
            text=body_prompt_text,
            choices=(body_choice,),
        ),
    )
    backend.add_event(ref, "idle", message=body_reply)
    await manager.refresh(s.id)
    await manager.send(s.id, body_send, request_id="r-priv-2")

    # エラーのメッセージに本文が含まれていても、ログには型名しか出ないこと
    caplog.set_level(logging.WARNING)
    backend.fail_next("status", RuntimeError(body_error))
    await manager.refresh(s.id)
    assert "RuntimeError" in caplog.text
    assert body_error not in caplog.text

    # DB 内の全テーブル・全行・全列を走査して、どの本文も一切保存されていないことを確かめる
    markers = (
        body_instruction,
        body_reply,
        body_prompt_text,
        body_choice,
        body_send,
        body_error,
    )
    tables = await store.fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    assert {r["name"] for r in tables} >= {"hub_sessions", "hub_events"}
    for tbl in tables:
        table_name = str(tbl["name"])
        for row in await store.fetchall(f"SELECT * FROM {table_name}"):
            for col_value in dict(row).values():
                text_val = "" if col_value is None else str(col_value)
                for marker in markers:
                    assert marker not in text_val, f"{table_name} に本文が漏れています"


async def test_recover_on_restart(store: Store, clock: Clock) -> None:
    observed_states_during_recover: dict[str, str] = {}

    class InspectingBackend(FakeBackend):
        async def capabilities(self) -> Capabilities:
            # recover の冒頭で全 open セッションが unknown に commit 済みであることを確認
            rows = await store.fetchall("SELECT id, state FROM hub_sessions WHERE is_open = 1")
            for r in rows:
                observed_states_during_recover.setdefault(str(r["id"]), str(r["state"]))
            return await super().capabilities()

    backend = InspectingBackend(name="orca")
    mgr1 = SessionManager(
        store, {"orca": backend}, "orca", ["tsumugi"], max_sessions=4, clock=clock
    )

    # 1. 稼働中で再起動中に新しい出来事が起きたセッション
    s_active = await mgr1.start(
        platform="discord",
        thread_id="th-active",
        workspace_key="tsumugi",
        instruction="1",
        request_id="r1",
    )
    assert s_active.external_id is not None
    ref_active = SessionRef("orca", s_active.external_id)
    backend.add_event(ref_active, "running", message="前")
    await mgr1.refresh(s_active.id)

    # 2. 再起動中に外部から消えたセッション
    s_gone = await mgr1.start(
        platform="discord",
        thread_id="th-gone",
        workspace_key="tsumugi",
        instruction="2",
        request_id="r2",
    )
    assert s_gone.external_id is not None
    ref_gone = SessionRef("orca", s_gone.external_id)

    # 3. start の結果が不明で external_id が NULL のセッション
    backend.fail_next("start", OutcomeUnknownError("unknown"))
    with pytest.raises(OutcomeUnknownError):
        await mgr1.start(
            platform="discord",
            thread_id="th-null",
            workspace_key="tsumugi",
            instruction="3",
            request_id="r3",
        )
    s_null = await mgr1.find_by_thread("discord", "th-null")
    assert s_null is not None
    assert s_null.external_id is None

    # 4. 閉じたセッション(recover の対象外)
    s_closed = await mgr1.start(
        platform="discord",
        thread_id="th-closed",
        workspace_key="tsumugi",
        instruction="4",
        request_id="r4",
    )
    await mgr1.close(s_closed.id)
    stop_count_before_restart = backend.called_ops().count("stop")

    # 再起動の間の外部変化
    backend.add_event(ref_active, "idle", message="再起動中に完了")
    backend.forget(ref_gone)

    # 同じ DB で新しい SessionManager を作り recover する
    observed_states_during_recover.clear()
    mgr2 = SessionManager(
        store, {"orca": backend}, "orca", ["tsumugi"], max_sessions=4, clock=clock
    )
    await mgr2.recover()

    # stop などの外部を変える操作は一度も呼ばれていないこと
    assert backend.called_ops().count("stop") == stop_count_before_restart

    # open セッションはいったんすべて unknown を経由していること
    assert observed_states_during_recover[s_active.id] == "unknown"
    assert observed_states_during_recover[s_gone.id] == "unknown"
    assert observed_states_during_recover[s_null.id] == "unknown"
    assert s_closed.id not in observed_states_during_recover

    # 突き合わせ後の状態
    after_active = await mgr2.get(s_active.id)
    assert after_active.state == "idle"
    assert after_active.online is True

    after_gone = await mgr2.get(s_gone.id)
    assert after_gone.state == "stopped"
    assert after_gone.online is True

    after_null = await mgr2.get(s_null.id)
    assert after_null.state == "unknown"

    after_closed = await mgr2.get(s_closed.id)
    assert after_closed.is_open is False
    assert after_closed.state == "stopped"

    updates = drain_updates(mgr2)
    assert HubUpdate(s_active.id, "idle", message="再起動中に完了", prompt=None) in updates
    assert HubUpdate(s_gone.id, "stopped", message=None, prompt=None) in updates


async def test_stop_persists_intent_before_calling_backend_and_maps_failed_to_stopped(
    store: Store, clock: Clock
) -> None:
    stop_requested_in_db_at_call: list[int] = []

    class CheckingStopBackend(FakeBackend):
        async def stop(self, ref: SessionRef) -> None:
            row = await store.fetchone(
                "SELECT stop_requested FROM hub_sessions WHERE external_id = ?",
                (ref.external_id,),
            )
            assert row is not None
            stop_requested_in_db_at_call.append(int(row["stop_requested"]))
            await super().stop(ref)

    backend = CheckingStopBackend(name="orca")
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-stop",
        workspace_key="tsumugi",
        instruction="作業",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)

    # 1.「実行されていない」失敗では、呼ぶ時は 1 だが失敗後に元の 0 に戻る
    backend.fail_next("stop", BackendOfflineError("down"))
    with pytest.raises(BackendOfflineError):
        await mgr.stop(s.id)
    assert stop_requested_in_db_at_call == [1]
    info_after_offline = await mgr.get(s.id)
    assert info_after_offline.stop_requested is False
    assert info_after_offline.online is False

    # 2. 「結果が不明」の失敗では stop_requested=1 が残る。
    #    その後外部が failed を返しても stopped になる
    backend.fail_next("stop", TimeoutError("timeout"))
    with pytest.raises(OutcomeUnknownError):
        await mgr.stop(s.id)
    assert stop_requested_in_db_at_call == [1, 1]
    assert (await mgr.get(s.id)).stop_requested is True

    # Orca の端末 close のように外部が failed を報告しても、自分で止めたので stopped にする
    backend.add_event(ref, "failed", message="terminated")
    refreshed = await mgr.refresh(s.id)
    assert refreshed.state == "stopped"
    assert refreshed.is_open is True
    assert drain_updates(mgr) == [HubUpdate(s.id, "stopped", message="terminated", prompt=None)]

    # 停止を確認した後に遅れて running イベントが届いても stopped のまま
    backend.add_event(ref, "running", message="late")
    assert (await mgr.refresh(s.id)).state == "stopped"


async def test_stop_unsupported_and_unknown_session(store: Store, clock: Clock) -> None:
    no_stop_caps = replace(DEFAULT_CAPABILITIES, stop=False)
    b_nostop = FakeBackend(name="nostop", capabilities=no_stop_caps)
    mgr = SessionManager(store, {"nostop": b_nostop}, "nostop", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-ns",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    with pytest.raises(UnsupportedOperationError):
        await mgr.stop(s.id)
    assert (await mgr.get(s.id)).stop_requested is False
    with pytest.raises(UnsupportedOperationError):
        await mgr.close(s.id)
    assert (await mgr.get(s.id)).is_open is True

    # UnknownSessionError でも stop は成功扱いで stopped になる
    b_ok = FakeBackend(name="orca")
    mgr2 = SessionManager(store, {"orca": b_ok}, "orca", ["tsumugi"], clock=clock)
    s2 = await mgr2.start(
        platform="discord",
        thread_id="th-gone-stop",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r2",
    )
    assert s2.external_id is not None
    b_ok.forget(SessionRef("orca", s2.external_id))
    stopped = await mgr2.stop(s2.id)
    assert stopped.state == "stopped"
    assert stopped.is_open is True


async def test_send_requires_idle_online_and_never_retries_on_unknown_outcome(
    store: Store, clock: Clock, backend: FakeBackend
) -> None:
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-send",
        workspace_key="tsumugi",
        instruction="最初",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)

    # idle 以外の各状態(starting / running / waiting_approval / waiting_input)への send は拒否
    for non_idle in ("running", "waiting_approval", "waiting_input"):
        backend.add_event(ref, non_idle)
        with pytest.raises(InvalidStateError):
            await mgr.send(s.id, "だめ", request_id=f"bad-{non_idle}")
    assert backend.sent == []

    # idle に遷移すると送れる
    backend.add_event(ref, "idle")
    sent_info = await mgr.send(s.id, "追加指示1", request_id="send-1")
    assert sent_info.state == "running"
    assert backend.sent == [(ref, "追加指示1")]

    # 切断中の指示の拒否と、復旧後の送信(自動で古い指示を送ったりしない)
    backend.add_event(ref, "idle")
    backend.fail_next("events", BackendOfflineError("bridge down"))
    with pytest.raises(SessionOfflineError):
        await mgr.send(s.id, "切断中の指示", request_id="send-offline")
    assert (await mgr.get(s.id)).online is False
    assert len(backend.sent) == 1

    # ブリッジ復旧後: refresh 単体でも切断中の指示は送られず、新しい send は online に戻って通る
    recovered_info = await mgr.refresh(s.id)
    assert recovered_info.online is True
    assert recovered_info.state == "idle"
    assert len(backend.sent) == 1

    # 送信の結果が不明(TimeoutError -> OutcomeUnknownError): 自動で再送せず state='unknown' にする
    backend.fail_next("send", TimeoutError("socket timeout after write"))
    send_calls_before = backend.called_ops().count("send")
    with pytest.raises(OutcomeUnknownError):
        await mgr.send(s.id, "結果不明の指示", request_id="send-unknown")
    assert backend.called_ops().count("send") == send_calls_before + 1
    assert (await mgr.get(s.id)).state == "unknown"

    # バックエンド一覧に存在しない名前の行も offline として拒否する
    mgr_no_backend = SessionManager(store, {}, "orca", ["tsumugi"], clock=clock)
    assert (await mgr_no_backend.get(s.id)).online is False
    with pytest.raises(SessionOfflineError):
        await mgr_no_backend.send(s.id, "バックエンドなし", request_id="send-nobackend")

    # 閉じたセッションへの send は外部を呼ばずに SessionClosedError
    backend.add_event(ref, "idle")
    await mgr.close(s.id)
    ops_before_closed = len(backend.calls)
    with pytest.raises(SessionClosedError):
        await mgr.send(s.id, "閉じた後", request_id="send-closed")
    assert len(backend.calls) == ops_before_closed


async def test_resume_reuses_row_clears_cursor_and_accepts_reused_cursor_values(
    store: Store, clock: Clock
) -> None:
    class FixedCursorResumeBackend(FakeBackend):
        """resume 後の新セッションでも "dup-cursor-1" から cursor を振り直す偽バックエンド。"""

        def add_custom_event(
            self, ref: SessionRef, cursor: str, state: WorkState, message: str
        ) -> BackendEvent:
            session = self._get_session(ref)
            ev = BackendEvent(cursor=cursor, state=state, message=message)
            session.events.append(ev)
            return ev

    backend = FixedCursorResumeBackend(name="orca")
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-resume",
        workspace_key="tsumugi",
        instruction="最初",
        request_id="r1",
    )
    assert s.external_id is not None
    old_ref = SessionRef("orca", s.external_id)

    # stopped / failed 以外の状態では resume を拒否
    with pytest.raises(InvalidStateError):
        await mgr.resume(s.id, request_id="res-early")

    backend.add_custom_event(old_ref, "dup-cursor-1", "idle", "1回目の完了")
    await mgr.refresh(s.id)
    assert (await mgr.get(s.id)).cursor == "dup-cursor-1"
    drain_updates(mgr)

    await mgr.stop(s.id)
    assert (await mgr.get(s.id)).stop_requested is True

    resumed = await mgr.resume(s.id, request_id="res-1")
    assert resumed.id == s.id
    assert resumed.platform == "discord"
    assert resumed.thread_id == "th-resume"
    assert resumed.external_id is not None
    assert resumed.external_id != old_ref.external_id
    assert resumed.cursor is None
    assert resumed.stop_requested is False
    assert resumed.state == "starting"

    # DB の行数も 1 行のままであること
    all_sessions = await store.fetchall("SELECT id FROM hub_sessions")
    assert len(all_sessions) == 1

    # resume 後の新しい external_id で、以前と同じ cursor 文字列 "dup-cursor-1" が来ても取り込める
    new_ref = SessionRef("orca", resumed.external_id)
    backend.add_custom_event(new_ref, "dup-cursor-1", "idle", "再開後の完了")
    after = await mgr.refresh(s.id)
    assert after.state == "idle"
    assert after.cursor == "dup-cursor-1"
    assert drain_updates(mgr) == [HubUpdate(s.id, "idle", message="再開後の完了", prompt=None)]


async def test_silent_termination_detected_via_status_without_advancing_cursor(
    store: Store,
) -> None:
    class SilentExitBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__(name="orca")
            self.override_status: BackendEvent | None = None

        async def status(self, ref: SessionRef) -> BackendEvent:
            ev = await super().status(ref)
            return self.override_status if self.override_status is not None else ev

    silent_backend = SilentExitBackend()
    mgr = SessionManager(store, {"orca": silent_backend}, "orca", ["tsumugi"])
    s = await mgr.start(
        platform="discord",
        thread_id="th-silent",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    ev1 = silent_backend.add_event(ref, "running", message="作業中")
    await mgr.refresh(s.id)
    drain_updates(mgr)

    # events には何も追加されないまま、status だけが failed(新しい cursor 付き)に変わる
    silent_backend.override_status = BackendEvent(
        cursor="99999999", state="failed", message="status側の本文"
    )
    await mgr.poll_once()

    info = await mgr.get(s.id)
    assert info.state == "failed"
    # event_stream=True なので、間の出来事を飛ばさないよう cursor は進めない
    assert info.cursor == ev1.cursor
    # HubUpdate は message=None で積まれる
    assert drain_updates(mgr) == [HubUpdate(s.id, "failed", message=None, prompt=None)]
    last_ev = await store.fetchone(
        "SELECT cursor, state FROM hub_events WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
        (s.id,),
    )
    assert last_ev is not None
    assert tuple(last_ev) == (None, "failed")


async def test_polling_only_backend_without_event_stream(store: Store, clock: Clock) -> None:
    caps = replace(DEFAULT_CAPABILITIES, event_stream=False)
    backend = FakeBackend(name="poll", capabilities=caps)
    mgr = SessionManager(store, {"poll": backend}, "poll", ["tsumugi"], clock=clock)

    s = await mgr.start(
        platform="discord",
        thread_id="th-poll",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("poll", s.external_id)

    prompt = PendingPrompt(prompt_id="p1", kind="approval", text="許可確認")
    ev = backend.add_event(ref, "waiting_approval", message="確認待ち", prompt=prompt)
    info = await mgr.refresh(s.id)
    assert "events" not in backend.called_ops()
    assert info.state == "waiting_approval"
    assert info.cursor == ev.cursor
    assert drain_updates(mgr) == [
        HubUpdate(s.id, "waiting_approval", message="確認待ち", prompt=prompt)
    ]

    # 同じ cursor のままなら重複通知しない
    await mgr.refresh(s.id)
    assert drain_updates(mgr) == []

    # 再起動(recover)で state が unknown になった場合、
    # 取り込み済みの cursor でも状態変化として復元する(message なし)
    mgr2 = SessionManager(store, {"poll": backend}, "poll", ["tsumugi"], clock=clock)
    await mgr2.recover()
    assert (await mgr2.get(s.id)).state == "waiting_approval"
    assert drain_updates(mgr2) == [HubUpdate(s.id, "waiting_approval", message=None, prompt=prompt)]


async def test_note_is_passed_only_from_cursor_events(store: Store, clock: Clock) -> None:
    backend = FakeBackend(name="orca")
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-note",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    backend.add_event(ref, "waiting_approval")
    backend.add_event(ref, "idle", note="rejected")
    await mgr.refresh(s.id)
    assert drain_updates(mgr) == [
        HubUpdate(s.id, "waiting_approval"),
        HubUpdate(s.id, "idle", note="rejected"),
    ]

    # 再起動後の状態だけの復元では note は None になる
    mgr2 = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    await mgr2.recover()
    assert drain_updates(mgr2) == [HubUpdate(s.id, "idle", note=None)]


async def test_unknown_cursor_retries_once_with_after_none(
    store: Store, clock: Clock, backend: FakeBackend
) -> None:
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-recursor",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    ev1 = backend.add_event(ref, "running", message="1")
    await mgr.refresh(s.id)
    drain_updates(mgr)

    # DB の cursor を外部が知らない古い値に書き換え(外部の履歴ローテーション等の模擬)
    async with store.transaction() as conn:
        await conn.execute("UPDATE hub_sessions SET cursor = 'stale-cursor' WHERE id = ?", (s.id,))

    ev2 = backend.add_event(ref, "idle", message="2")
    refreshed_info = await mgr.refresh(s.id)
    assert refreshed_info.online is True
    assert refreshed_info.state == "idle"
    assert refreshed_info.cursor == ev2.cursor

    # events(after='stale-cursor') が失敗した後、events(after=None) が 1 回呼ばれ、
    # ev1 は重複除去されて ev2 だけ通知される
    event_calls = [c.args["after"] for c in backend.calls if c.op == "events"]
    assert event_calls[-2:] == ["stale-cursor", None]
    assert drain_updates(mgr) == [HubUpdate(s.id, "idle", message="2", prompt=None)]
    assert ev1.cursor != ev2.cursor


async def test_exponential_backoff_and_isolation_in_poll_once(store: Store, clock: Clock) -> None:
    b_flaky = FakeBackend(name="flaky")
    b_good = FakeBackend(name="good")
    mgr = SessionManager(
        store,
        {"flaky": b_flaky, "good": b_good},
        "flaky",
        ["tsumugi"],
        max_sessions=4,
        clock=clock,
    )

    s_flaky = await mgr.start(
        platform="discord",
        thread_id="th-flaky",
        workspace_key="tsumugi",
        instruction="1",
        request_id="r1",
        backend="flaky",
    )
    s_good = await mgr.start(
        platform="discord",
        thread_id="th-good",
        workspace_key="tsumugi",
        instruction="2",
        request_id="r2",
        backend="good",
    )
    assert s_flaky.external_id is not None
    assert s_good.external_id is not None
    ref_flaky = SessionRef("flaky", s_flaky.external_id)
    ref_good = SessionRef("good", s_good.external_id)

    def flaky_attempts() -> int:
        return b_flaky.called_ops().count("capabilities")

    # t=0: 1 回目の失敗 -> offline(次の試行まで 5s)。同時に s_good は影響を受けず更新される
    b_flaky.fail_next("capabilities", BackendOfflineError("down 1"))
    b_good.add_event(ref_good, "idle", message="good ok")
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 1
    assert (await mgr.get(s_flaky.id)).online is False
    assert (await mgr.get(s_good.id)).state == "idle"

    # t=4: 5s 未満なのでスキップされる
    clock.advance(4.0)
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 1

    # t=5: 2 回目の試行・失敗 -> 次の間隔は倍の 10s
    clock.advance(1.0)
    b_flaky.fail_next("capabilities", BackendOfflineError("down 2"))
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 2

    # t=14(前回から 9s): 10s 未満なのでスキップ
    clock.advance(9.0)
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 2

    # t=15(前回から 10s): 3 回目の試行・失敗 -> 倍は 20s だが max_backoff_sec=15s で頭打ち
    clock.advance(1.0)
    b_flaky.fail_next("capabilities", BackendOfflineError("down 3"))
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 3

    # t=29(前回から 14s): スキップ
    clock.advance(14.0)
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 3

    # t=30(前回から 15s): 復旧して成功 -> online に戻り backoff がリセットされる
    clock.advance(1.0)
    b_flaky.add_event(ref_flaky, "running", message="back")
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 4
    assert (await mgr.get(s_flaky.id)).online is True
    assert (await mgr.get(s_flaky.id)).state == "running"

    # backoff がリセットされたので、再び失敗した後の待ち時間は初回の 5s に戻る
    b_flaky.fail_next("capabilities", BackendOfflineError("down again"))
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 5
    clock.advance(5.0)
    await mgr.poll_once(interval_sec=5.0, max_backoff_sec=15.0)
    assert flaky_attempts() == 6
    assert (await mgr.get(s_flaky.id)).online is True


async def test_run_loop_cancellation_and_call_timeout(store: Store, clock: Clock) -> None:
    polled = asyncio.Event()
    rounds = 0
    slow_status = False

    class CountingBackend(FakeBackend):
        async def capabilities(self) -> Capabilities:
            nonlocal rounds
            rounds += 1
            if rounds >= 2:
                polled.set()
            return await super().capabilities()

        async def status(self, ref: SessionRef) -> BackendEvent:
            if slow_status:
                await asyncio.sleep(1.0)
            return await super().status(ref)

    b = CountingBackend(name="orca")
    mgr = SessionManager(
        store, {"orca": b}, "orca", ["tsumugi"], clock=clock, call_timeout_sec=0.05
    )
    s = await mgr.start(
        platform="discord",
        thread_id="th-run",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )

    task = asyncio.create_task(mgr.run(interval_sec=0.01, max_backoff_sec=1.0))
    async with asyncio.timeout(2.0):
        await polled.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # call_timeout_sec を超える応答遅延で読み取りが offline になること
    slow_status = True
    timed_out_info = await mgr.refresh(s.id)
    assert timed_out_info.online is False
    assert timed_out_info.state == "starting"


async def test_per_session_lock_serializes_operations_and_not_found(
    store: Store, clock: Clock
) -> None:
    in_refresh = asyncio.Event()
    allow_finish = asyncio.Event()
    order: list[str] = []

    class SlowRefreshBackend(FakeBackend):
        async def status(self, ref: SessionRef) -> BackendEvent:
            order.append("status_enter")
            in_refresh.set()
            await allow_finish.wait()
            order.append("status_exit")
            return await super().status(ref)

        async def stop(self, ref: SessionRef) -> None:
            order.append("stop")
            await super().stop(ref)

    b = SlowRefreshBackend(name="orca")
    mgr = SessionManager(store, {"orca": b}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-lock",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )

    t_refresh = asyncio.create_task(mgr.refresh(s.id))
    await in_refresh.wait()
    t_stop = asyncio.create_task(mgr.stop(s.id))
    await asyncio.sleep(0.01)
    # refresh がロックを持っている間、同じセッションの stop は始まらない
    assert order == ["status_enter"]
    allow_finish.set()
    await asyncio.gather(t_refresh, t_stop)
    assert order == ["status_enter", "status_exit", "stop"]

    # 存在しないセッション ID は SessionNotFoundError(HubError のサブクラス)
    assert issubclass(SessionNotFoundError, HubError)
    with pytest.raises(SessionNotFoundError):
        await mgr.get("no-such-id")
    with pytest.raises(SessionNotFoundError):
        await mgr.refresh("no-such-id")
    with pytest.raises(SessionNotFoundError):
        await mgr.send("no-such-id", "x", request_id="r")
    with pytest.raises(SessionNotFoundError):
        await mgr.stop("no-such-id")
    with pytest.raises(SessionNotFoundError):
        await mgr.resume("no-such-id", request_id="r")
    with pytest.raises(SessionNotFoundError):
        await mgr.close("no-such-id")


async def test_additional_error_branches_for_stop_resume_and_events(
    store: Store, clock: Clock
) -> None:
    no_resume_caps = replace(DEFAULT_CAPABILITIES, resume=False)
    b_nores = FakeBackend(name="nores", capabilities=no_resume_caps)
    mgr_nores = SessionManager(store, {"nores": b_nores}, "nores", ["tsumugi"], clock=clock)
    s_nr = await mgr_nores.start(
        platform="discord",
        thread_id="th-nores",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    await mgr_nores.stop(s_nr.id)
    with pytest.raises(UnsupportedOperationError):
        await mgr_nores.resume(s_nr.id, request_id="res-unsupported")

    # capabilities 読み取り失敗時は SessionOfflineError
    b_nores.fail_next("capabilities", BackendOfflineError("cap down"))
    with pytest.raises(SessionOfflineError):
        await mgr_nores.stop(s_nr.id)

    # resume の結果不明(OutcomeUnknownError / TimeoutError)で state='unknown' になる
    b = FakeBackend(name="orca")
    mgr = SessionManager(store, {"orca": b}, "orca", ["tsumugi"], clock=clock, max_sessions=4)
    s = await mgr.start(
        platform="discord",
        thread_id="th-res-err",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r2",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    b.add_event(ref, "failed")
    await mgr.refresh(s.id)
    b.fail_next("resume", BackendOfflineError("down"))
    with pytest.raises(BackendOfflineError):
        await mgr.resume(s.id, request_id="res-off")
    assert (await mgr.get(s.id)).state == "failed"
    assert (await mgr.get(s.id)).online is False

    b.fail_next("resume", TimeoutError("timeout"))
    with pytest.raises(OutcomeUnknownError):
        await mgr.resume(s.id, request_id="res-timeout")
    assert (await mgr.get(s.id)).state == "unknown"

    # external_id が NULL のセッションへの stop は InvalidStateError
    b.fail_next("start", OutcomeUnknownError("maybe"))
    with pytest.raises(OutcomeUnknownError):
        await mgr.start(
            platform="discord",
            thread_id="th-null-stop",
            workspace_key="tsumugi",
            instruction="x",
            request_id="r3",
        )
    s_null = await mgr.find_by_thread("discord", "th-null-stop")
    assert s_null is not None
    with pytest.raises(InvalidStateError):
        await mgr.stop(s_null.id)

    # 閉じたセッションへの stop と resume は SessionClosedError
    await mgr.close(s_null.id)
    with pytest.raises(SessionClosedError):
        await mgr.stop(s_null.id)
    with pytest.raises(SessionClosedError):
        await mgr.resume(s_null.id, request_id="res-closed")

    # cursor が None の最初から events が BackendError のときは再試行せず offline になる
    s_ev = await mgr.start(
        platform="discord",
        thread_id="th-ev-err",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r4",
    )
    b.fail_next("events", BackendError("broken stream"))
    ev_calls_before = b.called_ops().count("events")
    info_ev = await mgr.refresh(s_ev.id)
    assert info_ev.online is False
    assert b.called_ops().count("events") == ev_calls_before + 1


async def test_state_changes_recorded_in_hub_events_without_duplicates(
    manager: SessionManager,
    backend: FakeBackend,
    store: Store,
) -> None:
    async def fetch_events(
        session_id: str,
    ) -> list[tuple[str | None, str | None, str, str | None, str | None]]:
        rows = await store.fetchall(
            "SELECT external_id, cursor, state, prompt_id, prompt_kind"
            " FROM hub_events WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
        return [
            (
                r["external_id"],
                r["cursor"],
                str(r["state"]),
                r["prompt_id"],
                r["prompt_kind"],
            )
            for r in rows
        ]

    # start: create_session の時点で starting(external_id=None, cursor=None)が 1 行残る
    s = await manager.start(
        platform="discord",
        thread_id="th-events-lifecycle",
        workspace_key="tsumugi",
        instruction="初回指示",
        request_id="req-start",
    )
    assert s.external_id is not None
    first_ext = s.external_id
    assert drain_updates(manager) == []
    assert await fetch_events(s.id) == [(None, None, "starting", None, None)]

    # 外部で idle になると cursor 付きで 1 行増える(変化が無ければ再 refresh でも増えない)
    ref1 = SessionRef("orca", first_ext)
    ev_idle = backend.add_event(ref1, "idle", message="完了")
    await manager.refresh(s.id)
    assert len(drain_updates(manager)) == 1
    await manager.refresh(s.id)
    assert len(await fetch_events(s.id)) == 2

    # send -> stop ->(変化なしの再 stop)-> resume の並びが同じトランザクションで残る
    await manager.send(s.id, "追加指示", request_id="req-send")
    await manager.stop(s.id)
    count_after_stop = len(await fetch_events(s.id))
    await manager.stop(s.id)
    assert len(await fetch_events(s.id)) == count_after_stop

    resumed = await manager.resume(s.id, request_id="req-resume")
    assert resumed.external_id is not None
    second_ext = resumed.external_id
    assert drain_updates(manager) == []

    assert await fetch_events(s.id) == [
        (None, None, "starting", None, None),
        (first_ext, ev_idle.cursor, "idle", None, None),
        (first_ext, None, "running", None, None),
        (first_ext, None, "stopped", None, None),
        (second_ext, None, "starting", None, None),
    ]

    # start が結果不明で unknown になった行も記録され、既に unknown なら recover で増えない
    backend.fail_next("start", OutcomeUnknownError("unknown"))
    with pytest.raises(OutcomeUnknownError):
        await manager.start(
            platform="discord",
            thread_id="th-events-unknown",
            workspace_key="tsumugi",
            instruction="不明",
            request_id="req-unk",
        )
    s_unk = await manager.find_by_thread("discord", "th-events-unknown")
    assert s_unk is not None
    assert await fetch_events(s_unk.id) == [
        (None, None, "starting", None, None),
        (None, None, "unknown", None, None),
    ]
    await manager.recover()
    assert await fetch_events(s_unk.id) == [
        (None, None, "starting", None, None),
        (None, None, "unknown", None, None),
    ]


async def test_run_logs_exception_type_only_and_continues_next_cycle(
    store: Store,
    clock: Clock,
    backend: FakeBackend,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = SessionManager(store, {"orca": backend}, "orca", ["tsumugi"], clock=clock)
    s = await mgr.start(
        platform="discord",
        thread_id="th-run-err",
        workspace_key="tsumugi",
        instruction="x",
        request_id="r1",
    )
    assert s.external_id is not None
    ref = SessionRef("orca", s.external_id)
    backend.add_event(ref, "idle", message="復旧後の完了")

    body_msg = "SECRET_DB_LIST_OPEN_FAILURE"
    orig_list_open = mgr._repo.list_open
    calls = 0

    async def flaky_list_open() -> list[SessionRow]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError(body_msg)
        return await orig_list_open()

    monkeypatch.setattr(mgr._repo, "list_open", flaky_list_open)
    caplog.set_level(logging.WARNING)

    task = asyncio.create_task(mgr.run(interval_sec=0.01, max_backoff_sec=1.0))
    async with asyncio.timeout(2.0):
        upd = await mgr.updates.get()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls >= 2
    assert upd == HubUpdate(s.id, "idle", message="復旧後の完了", prompt=None)
    assert (await mgr.get(s.id)).state == "idle"
    assert "OperationalError" in caplog.text
    assert body_msg not in caplog.text


async def test_start_propagates_pre_backend_failure_without_calling_backend(
    manager: SessionManager,
    backend: FakeBackend,
    store: Store,
) -> None:
    async with store.transaction() as conn:
        await conn.execute(
            "CREATE TEMP TRIGGER fail_session_insert"
            " BEFORE INSERT ON hub_sessions"
            " BEGIN SELECT RAISE(ABORT, 'simulated create_session db failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="simulated create_session db failure"):
        await manager.start(
            platform="discord",
            thread_id="th-db-fail",
            workspace_key="tsumugi",
            instruction="開始前失敗",
            request_id="req-db-fail",
        )

    assert backend.calls == []
    assert await manager.find_by_thread("discord", "th-db-fail") is None
    assert await store.fetchall("SELECT * FROM hub_events") == []
