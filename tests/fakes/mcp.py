"""FakeMCP: MCP サーバーの代わり(起動の指定と呼び出しを記録する)。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tsumugi.core.llm.base import ToolSpec
from tsumugi.core.mcp_manager import LaunchSpec
from tsumugi.core.types import ToolResult

DEFAULT_TOOLS = {
    "filesystem": ["read_text_file", "write_file", "edit_file", "list_directory",
                   "read_multiple_files"],
    "memory": ["read_graph", "create_entities", "delete_entities"],
    "wikipedia": ["search_wikipedia"],
    "duckduckgo": ["search"],
}  # fmt: skip


class FakeServer:
    def __init__(self, owner: FakeMCP, spec: LaunchSpec) -> None:
        self.owner = owner
        self.spec = spec
        self.stopped = False
        self.killed = False
        self.crashed = asyncio.Event()  # サーバーが勝手に落ちた

    async def list_tools(self) -> list[ToolSpec]:
        names = self.owner.tools.get(self.spec.name, [])
        where = self.spec.env.get("MEMORY_FILE_PATH", "")
        return [ToolSpec(n, f"{n} の説明 {where}".rstrip(), {"type": "object"}) for n in names]

    async def wait_closed(self) -> None:
        await self.crashed.wait()

    def kill(self) -> None:
        self.killed = True
        if self.owner.exit_gate is not None:
            self.owner.exit_gate.set()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        self.owner.calls.append((self.spec, name, arguments))
        if self.crashed.is_set():
            raise ConnectionError("落ちています")
        if name in self.owner.blocked_tools:
            await self.owner.blocked_tools[name].wait()
        if self.owner.block is not None:
            await self.owner.block.wait()
        if self.owner.error is not None:
            raise self.owner.error
        return ToolResult(self.owner.results.get(f"{self.spec.name}.{name}", "ok"))


class FakeMCP:
    def __init__(self) -> None:
        self.tools = dict(DEFAULT_TOOLS)
        self.servers: list[FakeServer] = []
        self.calls: list[tuple[LaunchSpec, str, dict[str, Any]]] = []
        self.results: dict[str, str] = {}
        self.error: Exception | None = None
        self.block: asyncio.Event | None = None  # 呼び出しを止めておく
        self.fail_start: set[str] = set()
        self.blocked_tools: dict[str, asyncio.Event] = {}
        self.start_gate: asyncio.Event | None = None  # 起動を止めておく
        self.exit_gate: asyncio.Event | None = None  # 終了を止めておく

    @asynccontextmanager
    async def connect(self, spec: LaunchSpec) -> AsyncIterator[FakeServer]:
        if spec.name in self.fail_start:
            raise OSError("起動できません")
        if self.start_gate is not None:
            await self.start_gate.wait()
        server = FakeServer(self, spec)
        self.servers.append(server)
        try:
            yield server
        finally:
            if self.exit_gate is not None:
                await self.exit_gate.wait()
            server.stopped = True

    def called(self) -> list[str]:
        return [f"{spec.name}.{name}" for spec, name, _ in self.calls]
