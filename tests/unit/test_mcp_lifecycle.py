"""MCP プロセスの共有、取り消し、異常終了、後始末(独立レビューの指摘)。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, DAVE
from tests.fakes.mcp import FakeMCP
from tests.unit.test_mcp_manager import call, make_manager
from tsumugi.core.mcp_manager import MCPManager, stdio_connector

__all__ = ["make_manager"]

SERVER = Path(__file__).parents[1] / "fakes" / "stdio_server.py"


async def settle() -> None:
    await asyncio.sleep(0.05)


async def test_shared_tools_are_registered_even_if_the_starter_is_cancelled(
    make_manager: Callable[..., MCPManager],
) -> None:
    fake = FakeMCP()
    fake.start_gate = asyncio.Event()
    manager = make_manager(fake.connect, {"wikipedia": {"command": "wiki"}})
    starter = asyncio.create_task(manager.list_tools(BOB))
    await settle()
    waiter = asyncio.create_task(manager.list_tools(DAVE))
    await settle()
    starter.cancel()
    await settle()
    fake.start_gate.set()
    assert [t.name for t in await waiter] == ["wikipedia.search_wikipedia"]
    assert [t.name for t in await manager.list_tools(ALICE)] == ["wikipedia.search_wikipedia"]


@pytest.mark.parametrize("how", ["cancel", "error", "timeout"])
@pytest.mark.parametrize(
    ("server", "other"), [("wikipedia", DAVE), ("wikipedia", BOB), ("memory", BOB)]
)
async def test_one_failure_does_not_break_a_concurrent_call(
    make_manager: Callable[..., MCPManager], how: str, server: str, other: str
) -> None:
    fake = FakeMCP()
    fake.tools[server] = ["read_graph", "open_nodes", "search"]
    good, bad = fake.blocked_tools["read_graph"], fake.blocked_tools["open_nodes"] = (
        asyncio.Event(),
        asyncio.Event(),
    )
    manager = make_manager(fake.connect, call_timeout_sec=1)
    survive = call(f"{server}.read_graph")
    fail = call(f"{server}.open_nodes")
    if how == "timeout":  # 時間切れになる側を先に始め、もう一方の実行中に切れるようにする
        victim = asyncio.create_task(manager.call(BOB, fail))
        await asyncio.sleep(0.6)
        survivor = asyncio.create_task(manager.call(other, survive))
        await asyncio.sleep(0.6)  # victim だけが時間切れになる
    else:
        survivor = asyncio.create_task(manager.call(other, survive))
        await settle()
        victim = asyncio.create_task(manager.call(BOB, fail))
        await settle()
        if how == "cancel":
            victim.cancel()
        else:
            fake.error = RuntimeError("壊れた")
            bad.set()
    await settle()
    process = fake.servers[-1]
    fake.error = None
    assert not process.stopped  # ほかの呼び出し中は、止めない
    good.set()
    assert not (await survivor).is_error
    if how == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await victim
    else:
        assert (await victim).is_error
    await settle()
    assert process.stopped  # 最後の呼び出しが終わったら止める


async def test_tool_specs_are_kept_per_user(make_manager: Callable[..., MCPManager]) -> None:
    fake = FakeMCP()
    manager = make_manager(fake.connect)
    for user in (BOB, DAVE, BOB):
        specs = [t for t in await manager.list_tools(user) if t.name.startswith("memory.")]
        own = user.replace(":", "_")
        assert specs
        assert all(own in t.description for t in specs)


async def test_crashed_server_is_detected(make_manager: Callable[..., MCPManager]) -> None:
    fake = FakeMCP()
    manager = make_manager(fake.connect)
    await manager.call(BOB, call("memory.read_graph"))
    fake.servers[0].crashed.set()
    await settle()
    assert manager.running() == []
    assert not (await manager.call(BOB, call("memory.read_graph"))).is_error


async def test_cancelled_write_waits_for_the_process_to_stop(
    make_manager: Callable[..., MCPManager],
) -> None:
    fake = FakeMCP()
    fake.block, fake.exit_gate = asyncio.Event(), asyncio.Event()
    manager = make_manager(fake.connect)
    task = asyncio.create_task(manager.call(BOB, call("filesystem.write_file")))
    await settle()
    task.cancel()
    await settle()
    task.cancel()  # 2 回目の取り消しでも、待つのをやめない
    await settle()
    assert not task.done()
    fake.exit_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.servers[0].stopped
    assert not fake.servers[0].killed


async def test_stuck_process_is_killed_after_the_limit(
    make_manager: Callable[..., MCPManager],
) -> None:
    fake = FakeMCP()
    fake.block, fake.exit_gate = asyncio.Event(), asyncio.Event()
    manager = make_manager(fake.connect, stop_wait_sec=0.1)
    task = asyncio.create_task(manager.call(BOB, call("filesystem.write_file")))
    await settle()
    task.cancel()
    async with asyncio.timeout(3):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert fake.servers[0].killed


# ---- 実際の SDK とプロセス ----


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


def real(make: Callable[..., MCPManager], *extra: str) -> MCPManager:
    servers = {"wikipedia": {"command": sys.executable, "args": [str(SERVER), *extra]}}
    return make(stdio_connector, servers, environ=None)


async def _env(manager: MCPManager, **arguments: Any) -> str:
    return (await manager.call(BOB, call("wikipedia.env", **arguments))).content


@pytest.mark.parametrize("ending", ["stop", "crash"])
async def test_no_grandchild_survives(make_manager: Callable[..., MCPManager], ending: str) -> None:
    manager = real(make_manager, "--grandchild")
    await manager.start()
    pid = json.loads(await _env(manager))["grandchild"]
    assert _alive(pid)
    if ending == "stop":
        await manager.stop()
    else:
        await _env(manager, exit=True)
    async with asyncio.timeout(5):
        while _alive(pid):  # noqa: ASYNC110 (別プロセスの終了を調べる)
            await asyncio.sleep(0.05)


async def test_real_server_crash_is_detected_and_restarted(
    make_manager: Callable[..., MCPManager],
) -> None:
    manager = real(make_manager)
    await manager.start()
    await _env(manager, exit=True)
    async with asyncio.timeout(5):
        while manager.running():  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    assert "PATH" in await _env(manager)


async def test_real_session_kill(make_manager: Callable[..., MCPManager], tmp_path: Path) -> None:
    manager = real(make_manager, "--grandchild")
    await manager.start()
    pid = json.loads(await _env(manager))["grandchild"]
    process = next(iter(manager._processes.values()))
    session, _ = process.ready.result()
    session.kill()
    async with asyncio.timeout(5):
        await asyncio.wait([process.task])
        while _alive(pid):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    assert not list((tmp_path / "data" / "mcp_run").iterdir())  # pid ファイルは残さない
