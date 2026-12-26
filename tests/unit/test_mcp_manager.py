from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, DAVE
from tests.fakes.mcp import FakeMCP
from tsumugi.config.models import MCPConfig
from tsumugi.core.isolation import UserPaths
from tsumugi.core.levels import FetchPolicy, ToolLevels
from tsumugi.core.mcp_manager import MCPManager, stdio_connector
from tsumugi.core.policy import load_tool_levels
from tsumugi.core.types import ToolCall

SERVERS: dict[str, Any] = {
    "filesystem": {"scope": "per_user", "command": "fs", "args": ["${user_workspace}"]},
    "memory": {
        "scope": "per_user",
        "command": "mem",
        "env": {"MEMORY_FILE_PATH": "${user_memory_file}"},
    },
    "wikipedia": {"command": "wiki"},
    "code-interpreter": {"scope": "per_user", "runner": "sandbox"},
}


def call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(name.partition(".")[0], name, arguments)


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def make_manager(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    managers: list[MCPManager] = []

    def factory(connector: Any, servers: dict[str, Any] | None = None, **options: Any) -> Any:
        clock = options.pop("clock", Clock())
        environ = options.pop("environ", {"PATH": "/bin", "T_TOKEN": "secret"})
        extra = {k: options.pop(k) for k in ["stop_wait_sec"] if k in options}
        levels = options.pop("levels", None) or load_tool_levels()
        manager = MCPManager(
            MCPConfig.model_validate({"servers": servers or SERVERS, **options}),
            paths=UserPaths(tmp_path / "data"),
            levels=levels,
            run_dir=tmp_path / "data" / "mcp_run",
            connector=connector,
            environ=environ,
            monotonic=clock,
            **extra,
        )
        managers.append(manager)
        return manager

    yield factory
    for manager in managers:
        await manager.stop()


async def test_per_user_processes_and_env(
    make_manager: Callable[..., MCPManager], caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeMCP()
    manager = make_manager(fake.connect)
    await manager.start()
    assert manager.running() == [(None, "wikipedia")]
    names = {t.name for t in await manager.list_tools(BOB)}
    assert "filesystem.write_file" in names
    assert "filesystem.read_multiple_files" not in names
    assert "レベル表で使えません" in caplog.text
    assert "公開していないツール" in caplog.text
    await manager.call(BOB, call("filesystem.list_directory", path="x"))
    await manager.call(ALICE, call("filesystem.list_directory", path="x"))
    specs = [s.spec for s in fake.servers if s.spec.name == "filesystem"]
    assert len(specs) == 2
    assert specs[0].args != specs[1].args
    for server in fake.servers:
        assert "T_TOKEN" not in server.spec.env
        assert server.spec.env["PATH"] == "/bin"
        assert server.spec.cwd.name == "mcp_run"


async def test_idle_stop_and_limit(make_manager: Callable[..., MCPManager]) -> None:
    fake, clock = FakeMCP(), Clock()
    manager = make_manager(fake.connect, clock=clock, max_user_processes=2, idle_timeout_sec=100)
    await manager.start()
    await manager.call(BOB, call("memory.read_graph"))
    clock.now = 1
    await manager.call(ALICE, call("memory.read_graph"))
    clock.now = 2
    await manager.call(DAVE, call("memory.read_graph"))  # 一番古い BOB を止める
    assert {k[0] for k in manager.running() if k[0]} == {ALICE, DAVE}

    fake.block = asyncio.Event()
    busy = [
        asyncio.create_task(manager.call(user, call("memory.read_graph"))) for user in (ALICE, DAVE)
    ]
    await asyncio.sleep(0.05)
    result = await manager.call(BOB, call("memory.read_graph"))
    assert result.is_error
    clock.now = 1000
    manager.reap()  # 使用中は止めない
    assert len([k for k in manager.running() if k[0]]) == 2
    fake.block.set()
    await asyncio.gather(*busy)
    clock.now = 2000
    manager.reap()
    await asyncio.sleep(0.05)
    assert manager.running() == [(None, "wikipedia")]
    assert all(s.stopped for s in fake.servers if s.spec.name == "memory")


async def test_failures(make_manager: Callable[..., MCPManager]) -> None:
    fake = FakeMCP()
    fake.fail_start = {"wikipedia", "memory"}
    manager = make_manager(fake.connect, call_timeout_sec=1)
    await manager.start()
    assert {t.name.partition(".")[0] for t in await manager.list_tools(BOB)} == {"filesystem"}
    assert (await manager.call(BOB, call("memory.read_graph"))).is_error
    assert (await manager.call(BOB, call("duckduckgo.search"))).is_error
    fake.error = RuntimeError("壊れた")
    result = await manager.call(BOB, call("filesystem.list_directory", path="x"))
    assert result.is_error
    assert manager.running() == []  # 次は起動し直す
    fake.error, fake.block = None, asyncio.Event()
    assert "時間切れ" in (await manager.call(BOB, call("filesystem.list_directory"))).content
    task = asyncio.create_task(manager.call(BOB, call("filesystem.list_directory")))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager.running() == []  # 取り消したら、プロセスごと止める
    await manager.stop()
    assert (await manager.call(BOB, call("filesystem.list_directory"))).is_error


async def test_start_timeout(make_manager: Callable[..., MCPManager]) -> None:
    class Stuck:
        async def __aenter__(self) -> None:
            await asyncio.Event().wait()

        async def __aexit__(self, *exc: object) -> None:
            return None

    manager = make_manager(lambda spec: Stuck(), start_timeout_sec=1)
    result = await manager.call(BOB, call("wikipedia.search_wikipedia"))
    assert "起動できません" in result.content
    assert manager.running() == []


async def test_real_sdk_over_stdio(
    make_manager: Callable[..., MCPManager], monkeypatch: pytest.MonkeyPatch
) -> None:
    """公式 SDK の stdio 接続で、親の秘密の環境変数が子に渡らないことを確かめる。"""
    monkeypatch.setenv("T_TOKEN", "secret")
    monkeypatch.setenv("LAB_GEMINI_API_KEY", "secret")
    script = Path(__file__).parents[1] / "fakes" / "stdio_server.py"
    servers = {"wikipedia": {"command": sys.executable, "args": [str(script)]}}
    levels = ToolLevels({"wikipedia.env": "L0"}, FetchPolicy([]))
    manager = make_manager(stdio_connector, servers, environ=None, levels=levels)
    await manager.start()
    assert [t.name for t in await manager.list_tools(BOB)] == ["wikipedia.env"]
    result = await manager.call(BOB, call("wikipedia.env"))
    data = json.loads(result.content)
    assert "PATH" in data["env"]
    assert not {"T_TOKEN", "LAB_GEMINI_API_KEY"} & set(data["env"])
    assert data["cwd"].endswith("mcp_run")
    await manager.stop()
    assert manager.running() == []


async def test_late_release_does_not_touch_the_new_process(
    make_manager: Callable[..., MCPManager],
) -> None:
    fake = FakeMCP()
    manager = make_manager(fake.connect)
    fake.block = asyncio.Event()
    old = asyncio.create_task(manager.call(BOB, call("memory.read_graph")))
    await asyncio.sleep(0.05)
    failing = asyncio.create_task(manager.call(BOB, call("memory.read_graph")))
    await asyncio.sleep(0.05)
    failing.cancel()  # 古いプロセスを止める
    await asyncio.sleep(0.05)
    new = asyncio.create_task(manager.call(BOB, call("memory.read_graph")))
    await asyncio.sleep(0.05)
    old.cancel()  # 古い呼び出しの後始末は、新しいプロセスに影響しない
    await asyncio.sleep(0.05)
    assert manager.running() == [(BOB, "memory")]
    fake.block.set()
    assert not (await new).is_error


async def test_unlisted_and_odd_tool_names_are_hidden(
    make_manager: Callable[..., MCPManager],
) -> None:
    fake = FakeMCP()
    fake.tools["wikipedia"] = ["search_wikipedia", "added_by_update", "x" * 100]
    # 表に載っていても、LLM の API で使えない名前は見せない
    levels = ToolLevels(
        {"wikipedia.search_wikipedia": "L0", "wikipedia." + "x" * 100: "L0"}, FetchPolicy([])
    )
    manager = make_manager(fake.connect, levels=levels)
    await manager.start()
    names = [t.name for t in await manager.list_tools(BOB) if t.name.startswith("wikipedia.")]
    assert names == ["wikipedia.search_wikipedia"]
