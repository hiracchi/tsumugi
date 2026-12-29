"""HubService: 認可、承認、レベル、監査、本文ログ(Agent Hub の唯一の入口)。"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CAROL, CHANNEL, STRANGER, Env
from tests.fakes.adapter import PendingApproval
from tests.fakes.backend import FakeBackend
from tsumugi.core.hub import (
    HubAccessDeniedError,
    HubCaller,
    HubForbiddenError,
    HubNotApprovedError,
    HubService,
    HubUpdate,
    InvalidRequestError,
    InvalidStateError,
    SessionClosedError,
    SessionInfo,
    SessionLimitError,
    SessionOfflineError,
    SessionRef,
    StartSpec,
    UnknownWorkspaceError,
)
from tsumugi.core.levels import FetchPolicy, PolicyError, ToolLevels
from tsumugi.core.policy import default_policy_dir
from tsumugi.core.types import ApprovalResult, Level, ToolCall

# 本文が平文で残っていないかを調べるための目印
INSTRUCTION = "MARKER-INSTRUCTION-BODY テストを実行して"
REPLY = "MARKER-REPLY-BODY 完了しました"
SPEC_WS = "tsumugi"

ADMIN = HubCaller(requester=ALICE, platform="discord", channel_id=CHANNEL)


class Threads:
    def __init__(self) -> None:
        self.created: list[str] = []

    async def __call__(self) -> str:
        self.created.append(f"th-{len(self.created) + 1}")
        return self.created[-1]


class Hub:
    def __init__(self, env: Env, service: HubService, backend: FakeBackend) -> None:
        self.env = env
        self.service = service
        self.backend = backend
        self.threads = Threads()

    async def start(self, spec: StartSpec | None = None, caller: HubCaller = ADMIN) -> SessionInfo:
        return await self.service.start(
            spec or StartSpec(SPEC_WS, INSTRUCTION),
            caller,
            self.env.adapter,
            create_thread=self.threads,
        )

    def ops(self, name: str) -> int:
        return self.backend.called_ops().count(name)

    async def started(self) -> SessionInfo:
        self.env.auto_click(ALICE)
        info = await self.start()
        self.env.adapter.on_request = None
        return info

    async def stopped(self) -> SessionInfo:
        info = await self.started()
        return await self.service.stop(info.id, ADMIN, self.env.adapter)

    async def idle(self) -> SessionInfo:
        info = await self.started()
        assert info.external_id is not None
        self.backend.add_event(SessionRef("orca", info.external_id), "idle", message=REPLY)
        await self.service.poll_once()
        return info


def service_for(env: Env, backend: FakeBackend, **kw: Any) -> HubService:
    kw.setdefault("levels", env.levels)
    return HubService(
        store=env.store,
        backends={"orca": backend},
        default_backend="orca",
        workspaces=[SPEC_WS, "docs"],
        approvals=env.approvals,
        audit=env.audit,
        bodylog=env.bodylog,
        authorizer=env.auth,
        **kw,
    )


@pytest.fixture
async def hub(make_env: Callable[..., Any]) -> Hub:
    env: Env = await make_env("personal")
    backend = FakeBackend(name="orca")
    return Hub(env, service_for(env, backend), backend)


def levels_with(overrides: dict[str, str | None]) -> ToolLevels:
    """実際の表の `hub.*` だけを差し替える(None は行の削除)。"""
    table: dict[str, Any] = {
        "hub.start_session": "L3",
        "hub.resume_session": "L3",
        "hub.send": "L1",
        "hub.stop": "L1",
        "hub.close": "L1",
        "hub.read": "L0",
    }
    for name, value in overrides.items():
        if value is None:
            del table[name]
        else:
            table[name] = value
    return ToolLevels(table, FetchPolicy.load(default_policy_dir() / "fetch_allowlist.yaml"))


def clicker(who: str, *, approve: bool) -> Callable[[PendingApproval], Awaitable[None]]:
    async def click(pending: PendingApproval) -> None:
        pending.click(who, approve=approve)

    return click


async def audit_rows(env: Env) -> list[Any]:
    return await env.store.fetchall("SELECT * FROM audit_events ORDER BY id")


async def hub_events_of(env: Env) -> list[tuple[str, str | None]]:
    return [
        (r["event"], r["status"]) for r in await audit_rows(env) if r["event"].startswith("hub_")
    ]


async def body_rows(env: Env) -> list[tuple[str, str, str, str]]:
    rows = await env.bodylog._store.fetchall(
        "SELECT task_id, principal, kind, content FROM body_records ORDER BY id"
    )
    return [(r["task_id"], r["principal"], r["kind"], r["content"]) for r in rows]


# ---- 開始 ----


async def test_start_runs_only_after_approval(hub: Hub) -> None:
    async def check(pending: PendingApproval) -> None:
        assert hub.backend.calls == []
        assert hub.threads.created == []
        request = pending.request
        assert request.level == Level.L3
        assert request.call.name == "hub.start_session"
        assert request.summary.startswith("注意: ")
        assert "承認の対象外" in request.summary
        for part in ("orca", SPEC_WS, "Claude Code", INSTRUCTION):
            assert part in request.summary
        assert not pending.click(BOB)
        assert pending.click(ALICE)
        assert not pending.click(CAROL)  # 2 回目の回答は無効

    hub.env.adapter.on_request = check
    info = await hub.start()
    assert hub.ops("start") == 1
    assert info.thread_id == "th-1"
    assert await hub_events_of(hub.env) == [
        ("hub_session_started", "started"),
        ("hub_session_started", "success"),
    ]
    assert await hub.env.audit.verify()


async def test_long_instruction_is_attached_in_full(hub: Hub) -> None:
    long = "先頭" + "あ" * 3000 + "末尾"
    hub.env.auto_click(ALICE, approve=False)
    with pytest.raises(HubNotApprovedError):
        await hub.start(StartSpec(SPEC_WS, long))
    request = hub.env.adapter.requests[0].request
    assert request.full_text is not None
    assert long in request.full_text
    assert "文字を省略" in request.summary
    assert request.summary.startswith("注意: ")


async def test_adapter_that_cannot_show_full_text_means_no_start(hub: Hub) -> None:
    hub.env.adapter.cannot_attach = True
    with pytest.raises(HubNotApprovedError):
        await hub.start(StartSpec(SPEC_WS, "あ" * 3000))
    assert hub.ops("start") == 0
    assert hub.threads.created == []


@pytest.mark.parametrize("decision", ["denied", "timeout", "unavailable"])
async def test_not_approved_never_starts(make_env: Callable[..., Any], decision: str) -> None:
    options: dict[str, float] = {}
    if decision == "timeout":
        options["timeout_sec"] = 0.05
    elif decision == "unavailable":
        options["max_awaiting"] = 0
    env: Env = await make_env("personal", **options)
    if decision == "denied":
        env.auto_click(ALICE, approve=False)
    backend = FakeBackend(name="orca")
    hub = Hub(env, service_for(env, backend), backend)
    with pytest.raises(HubNotApprovedError) as ei:
        await hub.start()
    assert ei.value.decision == decision
    assert backend.calls == []
    assert hub.threads.created == []
    assert await env.store.fetchall("SELECT * FROM hub_sessions") == []
    assert await hub_events_of(env) == [("hub_session_started", "denied")]


async def test_approval_answer_from_non_eligible_is_refused(hub: Hub) -> None:
    async def forged(pending: PendingApproval) -> None:
        pending.future.set_result(ApprovalResult("approved", BOB))

    hub.env.adapter.on_request = forged
    with pytest.raises(HubNotApprovedError):
        await hub.start()
    assert hub.backend.calls == []


async def test_cancel_while_waiting_leaves_nothing_running(hub: Hub) -> None:
    task = asyncio.create_task(hub.start())
    pending = await hub.env.adapter.next_request()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pending.click(ALICE)
    assert hub.backend.calls == []
    assert hub.threads.created == []
    row = await hub.env.store.fetchone("SELECT decision FROM approvals")
    assert row is not None
    assert row["decision"] == "cancelled"


@pytest.mark.parametrize(
    "caller",
    [
        HubCaller(requester=BOB, platform="discord", channel_id=CHANNEL),
        HubCaller(requester=STRANGER, platform="discord", channel_id=CHANNEL),
        HubCaller(requester=ALICE, platform="slack", channel_id=CHANNEL),
    ],
    ids=["member", "stranger", "platform"],
)
async def test_non_admin_is_refused_for_every_operation(hub: Hub, caller: HubCaller) -> None:
    info = await hub.stopped()
    before = list(hub.backend.calls)
    adapter = hub.env.adapter
    requests = len(adapter.requests)
    operations: list[Callable[[], Awaitable[Any]]] = [
        lambda: hub.start(caller=caller),
        lambda: hub.service.resume(info.id, caller, adapter),
        lambda: hub.service.send(info.id, "x", caller, adapter),
        lambda: hub.service.stop(info.id, caller, adapter),
        lambda: hub.service.close(info.id, caller, adapter),
        lambda: hub.service.get(info.id, caller),
        lambda: hub.service.find_by_thread(info.thread_id, caller),
        lambda: hub.service.list_open(caller),
    ]
    for operation in operations:
        with pytest.raises(HubAccessDeniedError):
            await operation()
    assert hub.backend.calls == before
    assert len(adapter.requests) == requests
    denied = [e for e in await hub_events_of(hub.env) if e == ("hub_access_denied", "denied")]
    assert len(denied) == len(operations)


@pytest.mark.parametrize(
    ("spec", "error"),
    [
        (StartSpec("unlisted", INSTRUCTION), UnknownWorkspaceError),
        (StartSpec("../etc", INSTRUCTION), UnknownWorkspaceError),
        (StartSpec(SPEC_WS, INSTRUCTION, backend="other"), SessionOfflineError),
        (StartSpec(SPEC_WS, "  \n"), InvalidRequestError),
        (StartSpec(SPEC_WS, "bad \udc80"), InvalidRequestError),
        (StartSpec(SPEC_WS, "! rm -rf x"), InvalidRequestError),
        (StartSpec(SPEC_WS, "/permissions"), InvalidRequestError),
    ],
)
async def test_invalid_request_asks_no_approval(
    hub: Hub, spec: StartSpec, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await hub.start(spec)
    assert hub.env.adapter.requests == []
    assert hub.backend.calls == []
    assert hub.threads.created == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("instruction", "別の指示"),
        ("instruction", " "),
        ("workspace_key", "docs"),
        ("workspace_key", "unlisted"),
        ("backend", "other"),
    ],
)
async def test_change_after_approval_never_starts(hub: Hub, field: str, value: str) -> None:
    spec = StartSpec(SPEC_WS, INSTRUCTION)

    async def change_then_approve(pending: PendingApproval) -> None:
        setattr(spec, field, value)
        pending.click(ALICE)

    hub.env.adapter.on_request = change_then_approve
    with pytest.raises(
        (HubNotApprovedError, UnknownWorkspaceError, SessionOfflineError, InvalidRequestError)
    ):
        await hub.start(spec)
    assert hub.backend.calls == []
    assert hub.threads.created == []


async def test_changing_the_shown_request_does_not_change_what_runs(hub: Hub) -> None:
    async def tamper(pending: PendingApproval) -> None:
        pending.request.call.arguments["instruction"] = "画面側で書き換えた指示"
        pending.click(ALICE)

    hub.env.adapter.on_request = tamper
    await hub.start()
    assert hub.backend.calls[0].args["instruction"] == INSTRUCTION


async def test_session_limit_is_checked_before_asking(hub: Hub) -> None:
    await hub.started()
    await hub.started()
    requests = len(hub.env.adapter.requests)
    with pytest.raises(SessionLimitError):
        await hub.start()
    assert len(hub.env.adapter.requests) == requests
    assert hub.ops("start") == 2


# ---- 再開 ----


async def test_resume_runs_only_after_approval(hub: Hub) -> None:
    info = await hub.stopped()

    async def check(pending: PendingApproval) -> None:
        assert hub.ops("resume") == 0
        assert pending.request.level == Level.L3
        assert "承認の対象外" in pending.request.summary
        pending.click(ALICE)

    hub.env.adapter.on_request = check
    resumed = await hub.service.resume(info.id, ADMIN, hub.env.adapter)
    assert hub.ops("resume") == 1
    assert resumed.external_id != info.external_id


@pytest.mark.parametrize("decision", ["denied", "timeout", "unavailable"])
async def test_not_approved_never_resumes(make_env: Callable[..., Any], decision: str) -> None:
    env: Env = await make_env("personal", timeout_sec=0.3)
    backend = FakeBackend(name="orca")
    hub = Hub(env, service_for(env, backend), backend)
    info = await hub.stopped()
    if decision == "denied":
        env.auto_click(ALICE, approve=False)
    elif decision == "unavailable":

        async def unavailable(pending: PendingApproval) -> None:
            pending.future.set_result(ApprovalResult("unavailable"))

        env.adapter.on_request = unavailable
    with pytest.raises(HubNotApprovedError) as ei:
        await hub.service.resume(info.id, ADMIN, env.adapter)
    assert ei.value.decision == decision
    assert hub.ops("resume") == 0


@pytest.mark.parametrize("change", ["closed", "external", "running"])
async def test_resume_is_void_if_session_changes_while_waiting(hub: Hub, change: str) -> None:
    info = await hub.stopped()
    sql = {
        "closed": "UPDATE hub_sessions SET is_open = 0",
        "external": "UPDATE hub_sessions SET external_id = 'session-other'",
        "running": "UPDATE hub_sessions SET state = 'running'",
    }[change]

    async def change_then_approve(pending: PendingApproval) -> None:
        async with hub.env.store.transaction() as conn:
            await conn.execute(sql)
        pending.click(ALICE)

    hub.env.adapter.on_request = change_then_approve
    with pytest.raises((HubNotApprovedError, SessionClosedError, InvalidStateError)):
        await hub.service.resume(info.id, ADMIN, hub.env.adapter)
    assert hub.ops("resume") == 0


async def test_resume_requires_stopped_session(hub: Hub) -> None:
    info = await hub.started()
    requests = len(hub.env.adapter.requests)
    with pytest.raises(InvalidStateError):
        await hub.service.resume(info.id, ADMIN, hub.env.adapter)
    assert len(hub.env.adapter.requests) == requests
    assert hub.ops("resume") == 0


async def test_workspace_removed_from_config_is_not_resumed_or_instructed(hub: Hub) -> None:
    running = await hub.idle()
    stopped = await hub.stopped()
    service = service_for(hub.env, hub.backend)
    service._workspaces = frozenset({"docs"})  # 設定を変えて再起動した状態
    requests = len(hub.env.adapter.requests)
    hub.env.auto_click(ALICE)
    with pytest.raises(UnknownWorkspaceError):
        await service.resume(stopped.id, ADMIN, hub.env.adapter)
    with pytest.raises(UnknownWorkspaceError):
        await service.send(running.id, "続けて", ADMIN, hub.env.adapter)
    assert hub.ops("resume") == 0
    assert hub.ops("send") == 0
    assert len(hub.env.adapter.requests) == requests
    # 止める側の操作はできる
    assert (await service.close(running.id, ADMIN, hub.env.adapter)).is_open is False


# ---- レベル ----


@pytest.mark.parametrize("name", ["hub.start_session", "hub.resume_session", "hub.relay_approval"])
@pytest.mark.parametrize("lowered", ["L0", "L1", "L2"])
def test_l3_floor_cannot_be_lowered(name: str, lowered: str) -> None:
    with pytest.raises(PolicyError, match="緩くできません"):
        levels_with({name: lowered})


@pytest.mark.parametrize(
    "name",
    ["hub.send", "hub.answer", "hub.interrupt", "hub.stop", "hub.close", "hub.deny_approval"],
)
def test_l1_floor_cannot_be_lowered(name: str) -> None:
    with pytest.raises(PolicyError, match="緩くできません"):
        levels_with({name: "L0"})


def test_shipped_table_levels(hub: Hub) -> None:
    expected = {
        "start_session": Level.L3,
        "resume_session": Level.L3,
        "relay_approval": Level.L3,
        "send": Level.L1,
        "answer": Level.L1,
        "interrupt": Level.L1,
        "stop": Level.L1,
        "close": Level.L1,
        "deny_approval": Level.L1,
        "read": Level.L0,
    }
    for name, level in expected.items():
        assert hub.env.levels.hub_level(f"hub.{name}") == level
    assert hub.env.levels.hub_level("hub.unknown") == Level.L4


@pytest.mark.parametrize("value", [None, "L4"])
async def test_missing_or_l4_entry_forbids_start(hub: Hub, value: str | None) -> None:
    service = service_for(hub.env, hub.backend, levels=levels_with({"hub.start_session": value}))
    hub.env.auto_click(ALICE)
    with pytest.raises(HubForbiddenError):
        await service.start(
            StartSpec(SPEC_WS, INSTRUCTION), ADMIN, hub.env.adapter, create_thread=hub.threads
        )
    assert hub.backend.calls == []
    assert hub.env.adapter.requests == []


async def test_raised_level_asks_approval_for_send(hub: Hub) -> None:
    info = await hub.idle()
    service = service_for(hub.env, hub.backend, levels=levels_with({"hub.send": "L3"}))
    hub.env.auto_click(ALICE, approve=False)
    with pytest.raises(HubNotApprovedError):
        await service.send(info.id, "続けて", ADMIN, hub.env.adapter)
    assert hub.ops("send") == 0


async def test_llm_tool_path_can_never_use_hub(hub: Hub) -> None:
    levels = hub.env.levels
    workspace = hub.env.paths.workspace(ALICE)
    for name in (n for n in levels.known_tools() if n.startswith("hub.")):
        call = ToolCall("hub", name, {})
        assert levels.resolve(call, workspace=workspace).level == Level.L4
        assert not levels.may_allow(name)
    assert "hub" not in levels.usable_servers()
    outcome = await hub.env.run(ToolCall("hub", "hub.stop", {}), ALICE)
    assert outcome.status == "forbidden"
    assert hub.env.executor.calls == []


# ---- 指示と停止 ----


async def test_send_notifies_and_attributes_the_reply(hub: Hub) -> None:
    info = await hub.idle()
    requests = len(hub.env.adapter.requests)
    await hub.service.send(info.id, "MARKER-SECOND 続けて", ADMIN, hub.env.adapter)
    assert hub.ops("send") == 1
    assert len(hub.env.adapter.requests) == requests
    assert hub.env.adapter.sent[-1] == (CHANNEL, "Hub の操作を実行します: hub.send")
    assert info.external_id is not None
    hub.backend.add_event(SessionRef("orca", info.external_id), "idle", message="MARKER-ANSWER-2")
    await hub.service.poll_once()

    rows = await body_rows(hub.env)
    assert [(kind, content) for _, _, kind, content in rows] == [
        ("prompt", INSTRUCTION),
        ("reply", REPLY),
        ("prompt", "MARKER-SECOND 続けて"),
        ("reply", "MARKER-ANSWER-2"),
    ]
    assert rows[0][0] == rows[1][0]  # 返事は、指示の ID に結び付く
    assert rows[2][0] == rows[3][0]
    assert rows[0][0] != rows[2][0]
    assert {principal for _, principal, _, _ in rows} == {ALICE}


async def test_send_is_not_executed_if_notice_fails(hub: Hub) -> None:
    info = await hub.idle()
    hub.env.adapter.send_error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await hub.service.send(info.id, "続けて", ADMIN, hub.env.adapter)
    assert hub.ops("send") == 0
    assert (await hub_events_of(hub.env))[-1] == ("hub_instruction", "not_executed")


async def test_stop_and_close_need_no_approval_and_ignore_notice_failure(hub: Hub) -> None:
    info = await hub.started()
    requests = len(hub.env.adapter.requests)
    hub.env.adapter.send_error = RuntimeError("down")
    assert (await hub.service.stop(info.id, ADMIN, hub.env.adapter)).state == "stopped"
    assert (await hub.service.close(info.id, ADMIN, hub.env.adapter)).is_open is False
    assert len(hub.env.adapter.requests) == requests
    assert (await hub_events_of(hub.env))[-4:] == [
        ("hub_session_stopped", "started"),
        ("hub_session_stopped", "success"),
        ("hub_session_stopped", "started"),
        ("hub_session_stopped", "success"),
    ]


async def test_unknown_start_outcome_keeps_the_slot_until_close(hub: Hub) -> None:
    hub.env.auto_click(ALICE)
    hub.backend.fail_next("start", TimeoutError())
    with pytest.raises(Exception, match="不明"):
        await hub.start()
    assert (await hub_events_of(hub.env))[-1] == ("hub_session_started", "unknown")
    (info,) = await hub.service.list_open(ADMIN)
    assert info.state == "unknown"
    await hub.service.close(info.id, ADMIN, hub.env.adapter)
    assert await hub.service.list_open(ADMIN) == []


async def test_nothing_runs_if_audit_cannot_be_written(hub: Hub) -> None:
    async with hub.env.store.transaction() as conn:
        await conn.execute(
            "CREATE TEMP TRIGGER fail_hub_audit BEFORE INSERT ON audit_events"
            " WHEN NEW.event = 'hub_session_started'"
            " BEGIN SELECT RAISE(ABORT, 'audit down'); END"
        )
    hub.env.auto_click(ALICE)
    with pytest.raises(Exception, match="audit down"):
        await hub.start()
    assert hub.backend.calls == []
    assert hub.threads.created == []


# ---- 本文の扱い ----


async def test_bodies_are_only_in_bodylog(hub: Hub) -> None:
    info = await hub.idle()
    await hub.service.send(info.id, "MARKER-SECOND 続けて", ADMIN, hub.env.adapter)
    await hub.service.stop(info.id, ADMIN, hub.env.adapter)
    hub.env.auto_click(ALICE, approve=False)
    with pytest.raises(HubNotApprovedError):
        await hub.start(StartSpec(SPEC_WS, "MARKER-DENIED 指示"))

    tables = await hub.env.store.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    for table in tables:
        for row in await hub.env.store.fetchall(f"SELECT * FROM {table['name']}"):
            assert "MARKER-" not in " ".join(str(v) for v in tuple(row)), table["name"]
    assert any("MARKER-DENIED" in content for *_, content in await body_rows(hub.env))


async def test_updates_are_forwarded_and_survive_restart_attribution(hub: Hub) -> None:
    info = await hub.started()
    assert info.external_id is not None
    hub.backend.add_event(SessionRef("orca", info.external_id), "idle", message=REPLY)

    restarted = service_for(hub.env, hub.backend)
    await restarted.recover()
    updates: list[HubUpdate] = []
    while not restarted.updates.empty():
        updates.append(restarted.updates.get_nowait())
    assert [u.message for u in updates if u.message] == [REPLY]
    assert [k for *_, k, _ in await body_rows(hub.env)] == ["prompt", "reply"]


async def test_reply_is_delivered_even_if_bodylog_fails(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    info = await hub.started()
    assert info.external_id is not None
    hub.backend.add_event(SessionRef("orca", info.external_id), "idle", message=REPLY)

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("MARKER-DISK")

    monkeypatch.setattr(hub.env.bodylog, "write", broken)
    await hub.service.poll_once()
    messages = []
    while not hub.service.updates.empty():
        messages.append(hub.service.updates.get_nowait().message)
    assert REPLY in messages
    assert "OSError" in caplog.text
    assert "MARKER-" not in caplog.text


async def test_run_polls_until_cancelled(hub: Hub) -> None:
    info = await hub.started()
    assert info.external_id is not None
    while not hub.service.updates.empty():
        hub.service.updates.get_nowait()
    hub.backend.add_event(SessionRef("orca", info.external_id), "idle", message=REPLY)
    task = asyncio.create_task(hub.service.run(interval_sec=0.01))
    async with asyncio.timeout(5):
        update = await hub.service.updates.get()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert update.message == REPLY


# ---- 構成 ----


def test_only_the_service_uses_session_manager() -> None:
    """入口が `SessionManager` を直接使うと、認可と承認を迂回できる。"""
    source = Path(__file__).resolve().parents[2] / "src" / "tsumugi"
    allowed = {source / "core" / "hub" / "session.py", source / "core" / "hub" / "service.py"}
    users: list[str] = []
    for path in source.rglob("*.py"):
        if path in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.ImportFrom):
                names = [a.name for a in node.names]
            if "SessionManager" in names:
                users.append(str(path.relative_to(source)))
    assert users == []
