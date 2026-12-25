"""MCPManager: MCP サーバーのプロセス管理(docs/DESIGN.md 5.3 節)。

- `scope: per_user` のサーバーは、(ユーザー, サーバー)ごとに別プロセスにする。初回に起動し、
  一定時間使わなければ止める。同時に起動する数にも上限がある。
- 子プロセスには、決まった環境変数と、設定の `env` だけを渡す(親の秘密を渡さない)。
- サーバーは監督プロセス(`mcp_supervisor`)の下で動かし、終了後に子孫が残らないようにする。
- 失敗や取り消しのあったプロセスは、新しい呼び出しには使わず、実行中の呼び出しがなくなったら
  止める。ユーザー別のプロセスは、止まるまで(上限つきで)呼び出し元に戻らない。
- ここは実行するだけで、承認はしない。呼び出しは必ず ToolGate を通すこと。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import PaginatedRequestParams, TextContent

from tsumugi.config.models import MCPConfig, MCPServerConfig
from tsumugi.core import mcp_supervisor
from tsumugi.core.isolation import UserPaths
from tsumugi.core.levels import ToolLevels
from tsumugi.core.llm.base import ToolSpec
from tsumugi.core.store.db import uncancellable
from tsumugi.core.types import PrincipalId, ToolCall, ToolResult

logger = logging.getLogger(__name__)

# MCP サーバーに引き継ぐ親の環境変数。ここにないもの(トークン、API キーなど)は渡さない
INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "NPM_CONFIG_CACHE",
                 "UV_CACHE_DIR")  # fmt: skip
_MAX_LIST_PAGES = 20
# 取り消した呼び出しのプロセスが止まるのを待つ上限。超えたら強制終了する
STOP_WAIT_SEC = 10.0
_KILL_WAIT_SEC = 5.0
# LLM の API で使える名前(ワイルドカードのサーバーは、任意の名前を公開できる)
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,48}")


@dataclass(frozen=True)
class LaunchSpec:
    name: str
    command: str
    args: tuple[str, ...]
    env: dict[str, str] = field(repr=False)
    cwd: Path


class MCPSession(Protocol):
    async def list_tools(self) -> list[ToolSpec]:
        """公開しているツール(名前は `server.` を含まない)。"""
        ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult: ...

    async def wait_closed(self) -> None:
        """サーバーが終了する(接続が閉じる)まで待つ。"""
        ...

    def kill(self) -> None:
        """サーバーのプロセスを、子孫ごと強制終了する。"""
        ...


Connector = Callable[[LaunchSpec], AbstractAsyncContextManager[MCPSession]]


class _SdkSession:
    def __init__(self, session: ClientSession, closed: asyncio.Event, group: int | None) -> None:
        self._session = session
        self._closed = closed
        self._group = group  # 監督プロセスの pid(プロセスグループの ID)

    async def wait_closed(self) -> None:
        await self._closed.wait()

    def kill(self) -> None:
        if self._group is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._group, signal.SIGKILL)

    async def list_tools(self) -> list[ToolSpec]:
        tools: list[ToolSpec] = []
        cursor: str | None = None
        for _ in range(_MAX_LIST_PAGES):
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            page = await self._session.list_tools(params=params)
            tools += [ToolSpec(t.name, t.description or "", t.input_schema) for t in page.tools]
            cursor = page.next_cursor
            if not cursor:
                break
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        result = await self._session.call_tool(name, arguments)
        content = getattr(result, "content", None)
        if content is None:
            return ToolResult("対応していない形式の応答です", is_error=True)
        parts = [
            c.text if isinstance(c, TextContent) else f"[{c.type} の内容は表示できません]"
            for c in content
        ]
        return ToolResult("\n".join(parts), is_error=bool(getattr(result, "is_error", False)))


def _read_pid(path: Path) -> int | None:
    try:
        pid = int(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None
    return pid if pid > 1 else None


@asynccontextmanager
async def stdio_connector(spec: LaunchSpec) -> AsyncIterator[MCPSession]:
    pid_file = spec.cwd / f"{uuid.uuid4().hex}.pid"
    supervisor = ["-I", "-m", mcp_supervisor.__name__, str(pid_file)]
    params = StdioServerParameters(
        command=sys.executable,
        args=[*supervisor, spec.command, *spec.args],
        env=spec.env,
        cwd=spec.cwd,
    )
    closed = asyncio.Event()
    try:
        async with stdio_client(params) as (read, write):
            # SDK は接続が閉じたことを知らせないので、受信を中継して終わりを検出する
            send, receive = anyio.create_memory_object_stream[Any](0)

            async def relay() -> None:
                try:
                    async with send:
                        async for item in read:
                            await send.send(item)
                except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                    pass
                finally:
                    closed.set()

            relaying = asyncio.create_task(relay())
            try:
                async with ClientSession(receive, write) as session:
                    await session.initialize()
                    yield _SdkSession(session, closed, _read_pid(pid_file))
            finally:
                relaying.cancel()
                await asyncio.wait([relaying])
    finally:
        pid_file.unlink(missing_ok=True)


Key = tuple[str | None, str]  # (ユーザー, サーバー)。shared はユーザーが None


class _Process:
    """1 プロセス。接続の開始と終了を、同じ asyncio タスクの中で行う。"""

    def __init__(self, spec: LaunchSpec, connector: Connector, now: float) -> None:
        self.ready: asyncio.Future[tuple[MCPSession, list[ToolSpec]]] = (
            asyncio.get_running_loop().create_future()
        )
        self.ready.add_done_callback(lambda f: f.cancelled() or f.exception())
        self.stop = asyncio.Event()
        self.in_use = 0
        self.last_used = now
        self.registered = False  # ツール一覧を記録した
        self.task = asyncio.create_task(self._run(spec, connector))

    async def _run(self, spec: LaunchSpec, connector: Connector) -> None:
        try:
            async with connector(spec) as session:
                tools = await session.list_tools()
                if not self.ready.done():
                    self.ready.set_result((session, tools))
                waits = [
                    asyncio.create_task(self.stop.wait()),
                    asyncio.create_task(session.wait_closed()),
                ]
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for wait in waits:
                        wait.cancel()
                if not self.stop.is_set():
                    logger.warning("MCP サーバー %s が終了しました", spec.name)
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # 接続の実装は ExceptionGroup も投げる
            logger.warning("MCP サーバー %s が終了しました: %s", spec.name, type(e).__name__)
        finally:
            if not self.ready.done():
                self.ready.set_exception(RuntimeError("MCP サーバーを起動できません"))

    @property
    def dead(self) -> bool:
        return self.task.done()

    def shutdown(self) -> None:
        self.stop.set()
        if not self.ready.done():
            self.task.cancel()

    def kill(self) -> None:
        if self.ready.done() and not self.ready.cancelled() and self.ready.exception() is None:
            self.ready.result()[0].kill()
        self.stop.set()


class MCPManager:
    def __init__(
        self,
        config: MCPConfig,
        *,
        paths: UserPaths,
        levels: ToolLevels,
        run_dir: Path,
        connector: Connector = stdio_connector,
        environ: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        stop_wait_sec: float = STOP_WAIT_SEC,
    ) -> None:
        self._servers = {n: s for n, s in config.servers.items() if s.command is not None}
        for name, server in config.servers.items():
            if server.runner == "sandbox":
                logger.warning("MCP サーバー %s(runner: sandbox)は未実装です(M3)", name)
        self._config = config
        self._paths = paths
        self._levels = levels
        # npx はカレントディレクトリの node_modules を優先するので、ユーザーが書ける場所にしない
        run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._run_dir = run_dir
        self._connector = connector
        self._environ = os.environ if environ is None else environ
        self._monotonic = monotonic
        self._processes: dict[Key, _Process] = {}
        self._closing: set[_Process] = set()  # 一覧から外したが、まだ終わっていない
        self._stop_wait = stop_wait_sec
        # 見せてよいツール。説明やスキーマは利用者ごとに違いうるので、プロセスと同じ単位で持つ
        self._specs: dict[Key, list[ToolSpec]] = {}
        self._reconciled: set[str] = set()  # レベル表との突き合わせを出したサーバー
        self._reaper: asyncio.Task[None] | None = None
        self._closed = False

    def running(self) -> list[Key]:
        return [k for k, p in self._processes.items() if not p.dead]

    def _launch_spec(self, name: str, principal: PrincipalId | None) -> LaunchSpec:
        server: MCPServerConfig = self._servers[name]
        assert server.command is not None

        def expand(value: str) -> str:
            return value if principal is None else self._paths.expand(value, principal)

        env = {k: self._environ[k] for k in INHERITED_ENV if k in self._environ}
        env.update({k: expand(v) for k, v in server.env.items()})
        return LaunchSpec(
            name, server.command, tuple(expand(a) for a in server.args), env, self._run_dir
        )

    async def start(self) -> None:
        """共有のサーバーを起動し、休止したプロセスの停止を始める。"""
        for name, server in self._servers.items():
            if server.scope == "shared":
                try:
                    process, _ = await self._acquire((None, name))
                except Exception as e:
                    logger.warning("MCP サーバー %s を起動できません: %s", name, type(e).__name__)
                else:
                    self._release(process)
        self._reaper = asyncio.create_task(self._reap_loop())

    async def stop(self) -> None:
        self._closed = True
        if self._reaper is not None:
            self._reaper.cancel()
            await asyncio.wait([self._reaper])
        for key in list(self._processes):
            self._discard(key)
        for process in list(self._closing):
            process.shutdown()  # 呼び出しの終わりを待っていたものも止める
        tasks = {p.task for p in self._closing}
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=10)
            if pending:
                for process in list(self._closing):
                    process.kill()
                    process.task.cancel()
                await asyncio.wait(pending)

    async def _reap_loop(self) -> None:
        interval = min(60.0, self._config.idle_timeout_sec / 2)
        while True:
            await asyncio.sleep(interval)
            self.reap()

    def reap(self) -> None:
        """使われていないユーザー別プロセスと、終了したプロセスを片付ける。"""
        now = self._monotonic()
        for key, process in list(self._processes.items()):
            idle = now - process.last_used >= self._config.idle_timeout_sec
            if process.in_use == 0 and (process.dead or (key[0] is not None and idle)):
                self._discard(key)

    def _discard(self, key: Key, expected: _Process | None = None) -> None:
        """一覧から外し、使用中でなければ終了を指示する(終了は待たない。取り消し中でも呼べる)。

        使用中なら、最後の `_release` で止める(ほかの呼び出しを巻き込まない)。
        `expected` を渡すと、作り直された別のプロセスは外さない。
        """
        process = self._processes.get(key)
        if process is None or (expected is not None and process is not expected):
            return
        del self._processes[key]
        self._closing.add(process)
        process.task.add_done_callback(lambda _: self._closing.discard(process))
        if process.in_use == 0:
            process.shutdown()

    async def _wait_stopped(self, process: _Process) -> None:
        """プロセスが止まるまで待つ。上限を超えたら、強制終了する。"""
        done, _ = await asyncio.wait([process.task], timeout=self._stop_wait)
        if done:
            return
        logger.warning("MCP サーバーが時間内に終了しないので、強制終了します")
        process.kill()
        done, _ = await asyncio.wait([process.task], timeout=_KILL_WAIT_SEC)
        if not done:
            process.task.cancel()
            await asyncio.wait([process.task], timeout=_KILL_WAIT_SEC)

    def _make_room(self) -> None:
        users = [(k, p) for k, p in self._processes.items() if k[0] is not None]
        if len(users) < self._config.max_user_processes:
            return
        idle = [(p.last_used, k) for k, p in users if p.in_use == 0]
        if not idle:
            raise RuntimeError("ユーザー別の MCP プロセスが上限です")
        self._discard(min(idle, key=lambda x: x[0])[1])

    async def _acquire(self, key: Key) -> tuple[_Process, MCPSession]:
        """プロセスを(なければ起動して)使用中にする。成功したら `_release` すること。"""
        if self._closed:
            raise RuntimeError("停止中です")
        process = self._processes.get(key)
        if process is not None and process.dead:
            self._discard(key)
            process = None
        if process is None:
            if key[0] is not None:
                self._make_room()
            spec = self._launch_spec(key[1], key[0])
            process = self._processes[key] = _Process(spec, self._connector, self._monotonic())
        process.in_use += 1
        try:
            async with asyncio.timeout(self._config.start_timeout_sec):
                session, tools = await asyncio.shield(process.ready)
        except BaseException:
            process.in_use -= 1
            ready = process.ready
            if ready.done():
                failed = ready.cancelled() or ready.exception() is not None
            else:  # 時間切れや取り消し。ほかに待っている呼び出しがなければ、止める
                failed = process.in_use == 0
            if failed:
                self._discard(key, process)
            raise
        if not process.registered:  # 起動させた呼び出しが取り消されても、記録する
            self._register(key, tools)
            process.registered = True
        return process, session

    def _release(self, process: _Process) -> None:
        process.in_use -= 1
        process.last_used = self._monotonic()
        if process.in_use == 0 and process in self._closing:
            process.shutdown()

    def _register(self, key: Key, tools: list[ToolSpec]) -> None:
        """公開されているツールとレベル表を突き合わせ、LLM に見せるもの(L4 以外)を覚える。"""
        server = key[1]
        if server not in self._reconciled:
            self._reconciled.add(server)
            self._reconcile(server, tools)
        self._specs[key] = [
            replace(t, name=f"{server}.{t.name}")
            for t in tools
            if _TOOL_NAME_RE.fullmatch(t.name) and self._levels.may_allow(f"{server}.{t.name}")
        ]

    def _reconcile(self, server: str, tools: list[ToolSpec]) -> None:
        published = {f"{server}.{t.name}" for t in tools}
        unknown = sorted(n for n in published if not self._levels.may_allow(n))
        missing = sorted(self._levels.table_tools(server) - published)
        if unknown:
            logger.warning(
                "MCP サーバー %s のツールのうち、次はレベル表で使えません(L4): %s",
                server,
                ", ".join(repr(n) for n in unknown),
            )
        if missing:
            logger.warning(
                "レベル表にあるが、MCP サーバー %s が公開していないツール: %s",
                server,
                ", ".join(missing),
            )

    async def list_tools(self, principal: PrincipalId) -> list[ToolSpec]:
        """LLM に見せるツール。起動できないサーバーは、含めない。"""
        specs: list[ToolSpec] = []
        for name, server in self._servers.items():
            key: Key = (principal if server.scope == "per_user" else None, name)
            if key not in self._specs:
                try:
                    process, _ = await self._acquire(key)
                except Exception as e:
                    logger.warning("MCP サーバー %s を使えません: %s", name, type(e).__name__)
                    continue
                self._release(process)
            specs += self._specs.get(key, [])
        return specs

    async def call(self, principal: PrincipalId, call: ToolCall) -> ToolResult:
        server = self._servers.get(call.server)
        prefix = f"{call.server}."
        if server is None or not call.name.startswith(prefix):
            return ToolResult("このツールのサーバーは設定されていません", is_error=True)
        key: Key = (principal if server.scope == "per_user" else None, call.server)
        try:
            process, session = await self._acquire(key)
        except Exception as e:
            return ToolResult(f"MCP サーバーを起動できません({type(e).__name__})", is_error=True)
        failed = True
        try:
            async with asyncio.timeout(self._config.call_timeout_sec):
                result = await session.call_tool(call.name.removeprefix(prefix), call.arguments)
            failed = False
        except TimeoutError:
            result = ToolResult("ツールの実行が時間切れになりました", is_error=True)
        except Exception as e:
            logger.warning("MCP のツール呼び出しに失敗しました: %s", type(e).__name__)
            result = ToolResult(f"ツールの実行に失敗しました({type(e).__name__})", is_error=True)
        finally:
            if failed:  # 取り消しを含む。処理が続かないように、プロセスごと止める
                self._discard(key, process)
            self._release(process)
            if failed and key[0] is not None:
                # 書き込みが続いているうちに、同じユーザーの次の書き込みを始めさせない
                await uncancellable(self._wait_stopped(process))
        return result
