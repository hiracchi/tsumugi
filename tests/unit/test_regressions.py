"""レビューで見つかった不具合の回帰テスト(番号はレビュー指摘の番号)。

ツールは実際には動かない。シェルの文字列は判定するだけで、実行しない。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tests.conftest import ALICE, BOB, CHANNEL, GUILD, Env, make_config
from tests.fakes.adapter import PendingApproval
from tsumugi.config import ConfigError, TsumugiConfig
from tsumugi.core.approval import describe_call
from tsumugi.core.audit import MAX_PLAIN_CHARS, split_tool_args
from tsumugi.core.levels import is_blocked_address
from tsumugi.core.policy import check_mcp_config, load_tool_levels
from tsumugi.core.safety import check_shell
from tsumugi.core.store import Store
from tsumugi.core.types import ApprovalResult, InboundMessage, ToolCall, is_valid_principal

# ---- 1. 取り消されたトランザクション ----


@pytest.fixture
async def table(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path / "t.db") as store:
        async with store.transaction() as conn:
            await conn.execute("CREATE TABLE t (v TEXT)")
        yield store


async def block_db_thread(store: Store) -> tuple[threading.Event, asyncio.Future[Any]]:
    """aiosqlite のスレッドを止め、次の操作が「実行待ち」で await している状態を作る。"""
    release = threading.Event()
    blocker = asyncio.ensure_future(store._conn._execute(release.wait, 5))  # type: ignore[no-untyped-call]
    await asyncio.sleep(0)
    return release, blocker


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize("cancels", [1, 3])
@pytest.mark.parametrize("stage", ["begin", "commit", "rollback"])
async def test_01_cancelled_transaction_leaves_connection_usable(
    table: Store, stage: str, cancels: int
) -> None:
    held: list[tuple[threading.Event, asyncio.Future[Any]]] = []
    blocked = asyncio.Event()

    async def hold() -> None:
        held.append(await block_db_thread(table))
        blocked.set()

    if stage == "begin":
        await hold()

    async def work() -> None:
        async with table.transaction() as conn:
            await conn.execute("INSERT INTO t VALUES ('x')")
            if stage != "begin":
                await hold()
            if stage == "rollback":
                raise RuntimeError("body")

    task = asyncio.create_task(work())
    async with asyncio.timeout(5):
        await blocked.wait()
    await settle()
    for _ in range(cancels):
        task.cancel()
        await settle()
    release, blocker = held[0]
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await blocker

    assert not table._conn.in_transaction
    async with asyncio.timeout(5), table.transaction() as conn:
        await conn.execute("INSERT INTO t VALUES ('after')")
    values = [r["v"] for r in await table.fetchall("SELECT v FROM t")]
    assert values == (["x", "after"] if stage == "commit" else ["after"])


# ---- 2. 期限と取り消しを握りつぶす Adapter ----


def swallowing_adapter(env: Env, waiting: asyncio.Event) -> None:
    async def request(*args: Any, **kwargs: Any) -> ApprovalResult:
        waiting.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(5)
        return ApprovalResult("approved", BOB)

    env.adapter.request_approval = request  # type: ignore[method-assign]


async def test_02_late_approval_is_timeout(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env(timeout_sec=0.05)
    swallowing_adapter(env, asyncio.Event())
    outcome = await env.run(env.call("code-interpreter.run", code="1"))
    assert outcome.status == "timeout"
    assert env.executor.calls == []


async def test_02_approval_after_deadline_without_cancel(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env(timeout_sec=0.02)

    async def request(*args: Any, **kwargs: Any) -> ApprovalResult:
        time.sleep(0.05)  # noqa: ASYNC251 - ループを止め、タイマーが動く前に返す
        return ApprovalResult("approved", BOB)

    env.adapter.request_approval = request  # type: ignore[method-assign]
    outcome = await env.run(env.call("code-interpreter.run", code="1"))
    assert outcome.status == "timeout"
    assert env.executor.calls == []


async def test_02_swallowed_cancel_does_not_execute(env: Env) -> None:
    waiting = asyncio.Event()
    swallowing_adapter(env, waiting)
    task = asyncio.create_task(env.run(env.call("code-interpreter.run", code="1")))
    async with asyncio.timeout(5):
        await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.executor.calls == []
    row = await env.store.fetchone("SELECT decision FROM approvals")
    assert row is not None
    assert row["decision"] == "cancelled"


async def test_02_swallowed_cancel_during_notice_does_not_execute(env: Env) -> None:
    waiting = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        waiting.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(5)

    env.adapter.send = send  # type: ignore[method-assign,assignment]
    task = asyncio.create_task(env.run(env.call("duckduckgo.search", query="q")))
    async with asyncio.timeout(5):
        await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.executor.calls == []
    assert ("tool_call", "cancelled") in await env.events()


# ---- 3. 対になっていないサロゲート ----

SURROGATE = "a\ud800b"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("code-interpreter.run", {"code": SURROGATE}),
        ("duckduckgo.search", {"query": SURROGATE}),
        ("sysinfo.get_status", {SURROGATE: 1}),
        ("sysinfo.get_status", {"a": [SURROGATE]}),
    ],
)
async def test_03_surrogate_arguments_are_forbidden(
    env: Env, name: str, arguments: dict[str, Any]
) -> None:
    outcome = await env.run(ToolCall(name.partition(".")[0], name, arguments))
    assert outcome.status == "forbidden"
    assert env.executor.calls == []
    assert await env.events() == [("tool_call", "forbidden")]


async def test_03_surrogates_in_other_audit_strings(env: Env) -> None:
    msg = InboundMessage(
        "discord", BOB, CHANNEL, None, "1", SURROGATE, command=SURROGATE, guild_id=GUILD
    )
    assert not (await env.auth.authorize(msg)).allowed
    outcome = await env.run(ToolCall(SURROGATE, f"{SURROGATE}.{SURROGATE}", {}))
    assert outcome.status == "forbidden"
    await env.audit.record("tool_call", task_id=SURROGATE, plain={SURROGATE: [SURROGATE]})
    await env.bodylog.write_attachment("t1", SURROGATE, b"x", principal=BOB)
    assert await env.audit.verify()


# ---- 4. code-interpreter との直列化 ----


async def test_04_code_run_cannot_slip_between_check_and_write(env: Env) -> None:
    running, finish = asyncio.Event(), asyncio.Event()
    target = env.paths.workspace(BOB) / "a"

    async def run_code(call: ToolCall) -> Any:
        running.set()
        await finish.wait()
        target.write_text("from code")
        return await env.executor(call)

    async def click(pending: PendingApproval) -> None:
        pending.click(
            BOB if pending.request.level == 2 else ALICE, approve=pending.request.level == 2
        )

    env.adapter.on_request = click
    code = asyncio.create_task(
        env.gate.run(
            env.call("code-interpreter.run", code="1"),
            env.context(task_id="code"),
            env.adapter,
            run_code,
        )
    )
    async with asyncio.timeout(5):
        await running.wait()
    write = asyncio.create_task(env.run(env.call("filesystem.write_file", path="a", content="x")))
    await asyncio.sleep(0.1)
    assert not write.done()
    finish.set()
    assert (await code).status == "executed"
    assert (await write).status == "denied"  # 上書きになったので L3
    assert [c.name for c in env.executor.calls] == ["code-interpreter.run"]


# ---- 5. シェル ----


@pytest.mark.parametrize(
    "command",
    [
        ">out reboot",
        "2>/dev/null sudo ls",
        "</dev/null shutdown -h now",
        "ls; >out reboot",
        "ls | 2>&1 reboot",
        "&>out reboot",
        "'rm' -rf /srv",
        'rm "-rf" /srv',
        "r\\m -rf /srv",
        "rm -r''f /srv",
        "rm $'-rf' /srv",
        'rm $"-rf" /srv',
        "'dd' if=a 'of'=/dev/sda",
    ],
)
def test_05_shell_bypasses(command: str) -> None:
    assert check_shell(command).blocked, command


def test_05_trailing_redirect_is_still_allowed() -> None:
    result = check_shell("cat a 2>/dev/null")
    assert not result.blocked
    assert result.has_redirect


# ---- 6. filesystem の引数 ----

PACKAGE = "@modelcontextprotocol/server-filesystem"


def filesystem_config(tmp_path: Path, command: str, args: list[str]) -> TsumugiConfig:
    data = make_config(tmp_path).model_dump()
    data["mcp"] = {
        "servers": {"filesystem": {"scope": "per_user", "command": command, "args": args}}
    }
    return TsumugiConfig.model_validate(data)


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("npx", ["-y", PACKAGE, "${user_workspace}", "${user_workspace}/.."]),
        ("npx", ["-y", PACKAGE, "${user_workspace}", "data"]),
        ("npx", ["-y", PACKAGE, "${user_workspace}", "${user_memory_file}"]),
        ("npx", ["-y", PACKAGE, "${user_workspace}/.."]),
        ("npx", ["-y", "other-package", "${user_workspace}"]),
        ("npx", [PACKAGE, "-y", "${user_workspace}"]),
        ("npx", ["--prefix=x", PACKAGE, "${user_workspace}"]),
        ("sh", ["-y", PACKAGE, "${user_workspace}"]),
    ],
)
def test_06_extra_filesystem_args(tmp_path: Path, command: str, args: list[str]) -> None:
    with pytest.raises(ConfigError):
        check_mcp_config(filesystem_config(tmp_path, command, args), load_tool_levels())


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("npx", ["-y", f"{PACKAGE}@1.2.3", "${user_workspace}"]),
        ("npx", ["--yes", PACKAGE, "${user_workspace}"]),
        ("mcp-server-filesystem", ["${user_workspace}"]),
    ],
)
def test_06_expected_filesystem_args(tmp_path: Path, command: str, args: list[str]) -> None:
    check_mcp_config(filesystem_config(tmp_path, command, args), load_tool_levels())


# ---- 7. IPv4 を埋め込んだ IPv6 ----


@pytest.mark.parametrize(
    "groups",
    [
        ("64", "ff9b", "", "a9fe", "a9fe"),  # NAT64
        ("64", "ff9b", "1", "", "a9fe", "a9fe"),  # NAT64(ローカル用)
        ("2002", "a9fe", "a9fe", "", "1"),  # 6to4
        ("2001", "0", "4136", "e378", "8000", "63bf", "5601", "5601"),  # Teredo
        ("", "", "ffff", "a9fe", "a9fe"),  # IPv4-mapped
        ("", "", "ffff", "0", "a9fe", "a9fe"),  # IPv4-translated
        ("", "", "a9fe", "a9fe"),  # IPv4-compatible
    ],
)
def test_07_embedded_ipv4_is_blocked(groups: tuple[str, ...]) -> None:
    assert is_blocked_address(":".join(groups))


# ---- 8. キー名の改行 ----


def test_08_key_cannot_forge_a_line() -> None:
    call = ToolCall(
        "code-interpreter",
        "code-interpreter.run",
        {"x\ncode: print(0)\t\r\u2028": "1", "code": "2"},
    )
    lines = describe_call(call).splitlines()
    assert len(lines) == 2
    assert lines[1] == "code: 2"


# ---- 9. 切り詰めの境界にある秘密 ----


def test_09_mask_before_truncating() -> None:
    secret = "x" * 40
    url = "https://user:" + secret + "@example.com/"
    head = "https://example.com/?" + "a" * (MAX_PLAIN_CHARS - 60) + "&u="
    plain, _ = split_tool_args(ToolCall("fetch", "fetch.fetch", {"url": head + url}))
    assert len(plain["url"]) <= MAX_PLAIN_CHARS
    assert "xxxx" not in plain["url"]


# ---- 10. 深い入れ子と、通知の失敗 ----


@pytest.mark.parametrize("depth", [100, 500, 5000])
async def test_10_deep_nesting_is_forbidden(env: Env, depth: int) -> None:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    outcome = await env.run(env.call("sysinfo.get_status", a=value))
    assert outcome.status == "forbidden"
    assert await env.events() == [("tool_call", "forbidden")]


async def test_10_failed_notice_is_recorded(env: Env) -> None:
    env.adapter.send_error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await env.run(env.call("duckduckgo.search", query="q"))
    assert (await env.events())[-1] == ("tool_call", "not_executed")
    row = await env.store.fetchone("SELECT detail_json FROM audit_events ORDER BY id DESC")
    assert row is not None
    assert "通知" in json.loads(row["detail_json"])["plain"]["reason"]


# ---- 11. 主体 ID の形式 ----


@pytest.mark.parametrize(
    "principal", ["a_b:c", "discord:1\n", "discord:" + "1" * 65, "discord:a/b", "discord:"]
)
def test_11_config_and_auth_agree(tmp_path: Path, principal: str) -> None:
    assert not is_valid_principal(principal)
    data = make_config(tmp_path).model_dump()
    data["auth"]["members"] = [{"id": principal, "name": "x"}]
    with pytest.raises(ValidationError):
        TsumugiConfig.model_validate(data)


async def test_01_cancelling_gate_at_various_times(env: Env) -> None:
    """レビューの再現手順: gate.run を時間をずらして取り消しても、DB は使い続けられる。"""
    for i in range(200):
        task = asyncio.create_task(env.run(env.call("sysinfo.get_status")))
        await asyncio.sleep(i * 0.00003)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert not env.store._conn.in_transaction, i
        assert not env.bodylog._store._conn.in_transaction, i
    assert (await env.run(env.call("sysinfo.get_status"))).status == "executed"
    assert await env.audit.verify()
