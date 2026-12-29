"""インスタンスの組み立て、起動、正常終了(docs/DESIGN.md 6.1 節)。

基盤への接続は、`Adapter` の Protocol を受け取るだけ(実装は adapters/ 側)。
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, cast

from tsumugi.adapters.base import Adapter, HubAdapter
from tsumugi.config.loader import LoadedConfig
from tsumugi.core.agent import AgentLoop
from tsumugi.core.approval import ApprovalService
from tsumugi.core.attachments import AttachmentProcessor
from tsumugi.core.audit import AuditLog
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog, run_purge_loop
from tsumugi.core.commands import Commands
from tsumugi.core.dispatcher import Dispatcher
from tsumugi.core.gate import ToolGate
from tsumugi.core.hub import AgentBackend, HubService
from tsumugi.core.hub.repo import HubRepo
from tsumugi.core.hub_entry import HubEntry
from tsumugi.core.isolation import UserPaths
from tsumugi.core.levels import ToolLevels
from tsumugi.core.llm.base import LLMProvider
from tsumugi.core.llm.presets import PresetRegistry, build_providers
from tsumugi.core.mcp_manager import Connector, MCPManager, stdio_connector
from tsumugi.core.policy import check_mcp_config, load_tool_levels
from tsumugi.core.prompts import Prompts
from tsumugi.core.queue import Job, TaskQueue
from tsumugi.core.runner import TaskRunner
from tsumugi.core.store.db import Store
from tsumugi.core.store.repos import HistoryRepo, SettingsRepo
from tsumugi.core.tools import Toolbox
from tsumugi.core.tools.fetch_guard import FetchTool
from tsumugi.core.types import InboundMessage

logger = logging.getLogger(__name__)

DB_NAME = "tsumugi.db"
MCP_RUN_DIR = "mcp_run"
RESTART_EXIT_CODE = 3

_Closer = Callable[[], Awaitable[None]]


class App:
    def __init__(self) -> None:
        self.restart_requested = False
        self.stopping = asyncio.Event()
        self.audit: AuditLog
        self.store: Store
        self.bodylog: BodyLog
        self.queue: TaskQueue
        self.mcp: MCPManager
        self.dispatcher: Dispatcher
        self._adapters: dict[str, Adapter] = {}
        self._runner: TaskRunner
        self._approvals: ApprovalService
        self._auth: Authorizer
        self._retain: tuple[_Closer, ...] = ()
        self._purge: asyncio.Task[None] | None = None
        self.hub: HubEntry | None = None
        self._closers: list[_Closer] = []  # 後に追加したものから閉じる

    def request_restart(self) -> None:
        self.restart_requested = True
        self.stopping.set()

    @classmethod
    async def build(
        cls,
        loaded: LoadedConfig,
        adapters: Sequence[Adapter],
        *,
        providers: Mapping[str, LLMProvider] | None = None,
        connector: Connector = stdio_connector,
        levels: ToolLevels | None = None,
        fetch: FetchTool | None = None,
        hub_backends: Mapping[str, AgentBackend] | None = None,
    ) -> App:
        """部品を組み立てる。失敗したら、開いたものを閉じて例外を上げる。

        `hub_backends` を渡し、設定の `hub.enabled` が true のときだけ Agent Hub を組み込む。
        """
        app = cls()
        try:
            await app._build(loaded, adapters, providers, connector, levels, fetch, hub_backends)
        except BaseException:
            await app.stop()
            raise
        return app

    async def _build(
        self,
        loaded: LoadedConfig,
        adapters: Sequence[Adapter],
        providers: Mapping[str, LLMProvider] | None,
        connector: Connector,
        levels: ToolLevels | None,
        fetch: FetchTool | None,
        hub_backends: Mapping[str, AgentBackend] | None,
    ) -> None:
        cfg = loaded.config
        data_dir = cfg.instance.data_dir
        self._adapters = {a.platform: a for a in adapters}
        if set(self._adapters) != {a.type for a in cfg.adapters}:
            raise ValueError("設定の adapters と、接続する Adapter が一致しません")
        levels = levels or load_tool_levels()
        check_mcp_config(cfg, levels)
        prompts = Prompts.load()

        self.store = await Store.open(data_dir / DB_NAME)
        self._closers.append(self.store.close)
        self.audit = AuditLog(
            self.store,
            instance=cfg.instance.name,
            hmac_key=loaded.env[cfg.audit.hmac_key_env].encode("utf-8"),
            retain_days=cfg.audit.retain_days,
        )
        self._auth = auth = Authorizer(cfg, audit=self.audit)
        self.bodylog = await BodyLog.open(
            data_dir, audit=self.audit, is_admin=auth.is_admin, retain_days=cfg.bodylog.retain_days
        )
        self._closers.append(self.bodylog.close)

        llm = dict(providers) if providers is not None else build_providers(cfg.llm, loaded.env)
        for provider in llm.values():
            self._closers.append(provider.close)
        presets = PresetRegistry(cfg.llm)

        paths = UserPaths(data_dir)
        self.mcp = MCPManager(
            cfg.mcp,
            paths=paths,
            levels=levels,
            run_dir=data_dir / MCP_RUN_DIR,
            connector=connector,
        )
        self._closers.append(self.mcp.stop)
        if "fetch" not in cfg.mcp.servers:
            fetch = None
        elif fetch is None:
            fetch = FetchTool(levels.fetch)
        toolbox = Toolbox(self.mcp, audit=self.audit, fetch=fetch)

        self._approvals = ApprovalService(
            self.store,
            self.audit,
            auth,
            allow_self_approval=cfg.approval.allow_self_approval,
            timeout_sec=cfg.approval.timeout_sec,
            max_awaiting=cfg.approval.max_awaiting,
        )
        gate = ToolGate(
            levels=levels,
            approvals=self._approvals,
            audit=self.audit,
            bodylog=self.bodylog,
            authorizer=auth,
            paths=paths,
        )
        self.queue = TaskQueue(
            self.store,
            self.audit,
            max_concurrent=cfg.queue.max_concurrent,
            max_pending_per_user=cfg.queue.max_pending_per_user,
            task_timeout_sec=cfg.queue.task_timeout_sec,
            is_admin=auth.is_admin,
        )
        history = HistoryRepo(self.store, limit=cfg.history.limit)
        settings = SettingsRepo(self.store)
        attachments = AttachmentProcessor(cfg.attachments)
        agent = AgentLoop(
            gate=gate,
            toolbox=toolbox,
            bodylog=self.bodylog,
            prompts=prompts,
            max_iterations=cfg.agent.max_iterations,
        )
        self._runner = TaskRunner(
            adapters=self._adapters,
            agent=agent,
            approvals=self._approvals,
            audit=self.audit,
            auth=auth,
            bodylog=self.bodylog,
            history=history,
            isolation=cfg.history.isolation,
            presets=presets,
            providers=llm,
            attachments=attachments,
            queue=self.queue,
        )
        self.queue.on_finished = self._runner.on_finished
        commands = Commands(
            auth=auth,
            audit=self.audit,
            bodylog=self.bodylog,
            store=self.store,
            queue=self.queue,
            history=history,
            settings=settings,
            presets=presets,
            on_restart=self.request_restart,
        )
        self.dispatcher = Dispatcher(
            adapters=self._adapters,
            auth=auth,
            bodylog=self.bodylog,
            queue=self.queue,
            commands=commands,
            presets=presets,
            attachments=attachments,
            settings=settings,
            deny_response=cfg.auth.deny_response,
            notify_members=cfg.bodylog.notify_members,
            retain_days=cfg.bodylog.retain_days,
        )
        if cfg.hub is not None and cfg.hub.enabled and hub_backends:
            self._build_hub(loaded, hub_backends, levels, auth)
        else:
            self.dispatcher.block_disabled_hub_threads(HubRepo(self.store).is_hub_thread)

    def _build_hub(
        self,
        loaded: LoadedConfig,
        backends: Mapping[str, AgentBackend],
        levels: ToolLevels,
        auth: Authorizer,
    ) -> None:
        cfg = loaded.config
        assert cfg.hub is not None
        adapters = {p: cast(HubAdapter, a) for p, a in self._adapters.items()}
        # 承認の待ち数を、ローカルのタスクと分ける
        approvals = ApprovalService(
            self.store,
            self.audit,
            auth,
            allow_self_approval=cfg.approval.allow_self_approval,
            timeout_sec=cfg.approval.timeout_sec,
            max_awaiting=cfg.approval.max_awaiting,
        )
        service = HubService(
            store=self.store,
            backends=backends,
            default_backend=next(iter(backends)),
            workspaces=cfg.hub.workspaces,
            levels=levels,
            approvals=approvals,
            audit=self.audit,
            bodylog=self.bodylog,
            authorizer=auth,
            max_sessions=cfg.hub.max_sessions,
        )
        self.hub = HubEntry(service, adapters, reply_denied=cfg.auth.deny_response == "reply")
        for adapter in adapters.values():
            adapter.enable_agent_commands(cfg.hub.workspaces)
        self.dispatcher.attach_hub(self.hub, adapters)

    def _allowed(self, msg: InboundMessage) -> bool:
        return self._auth.check_access(msg).allowed

    async def start(self) -> None:
        """前回のタスクを復元してから、受信と実行を始める。"""
        self._purge = asyncio.create_task(
            run_purge_loop([self.audit.purge_expired, self.bodylog.purge_expired])
        )
        await self._approvals.close_dangling()
        interrupted = await self.queue.recover(self._allowed)
        await self.mcp.start()
        for adapter in self._adapters.values():
            # 停止は、後に追加したものから。受信を止めるのは、キューを止めた後
            self._closers.append(adapter.stop)
            await adapter.start(self.dispatcher)
        for job in interrupted:
            # 通知の途中で止まった分は、次の起動で通知する
            await self._notify_interrupted(job)
            await self.queue.mark_notified(job.id)
        self._closers.append(self.queue.stop)
        self.queue.start(self._runner)
        if self.hub is not None:
            await self._start_hub(self.hub)

    async def _start_hub(self, hub: HubEntry) -> None:
        """Hub の起動に失敗しても、会話の機能は動かし続ける。"""
        try:
            self._closers.append(hub.stop)
            await hub.start()
        except Exception:
            logger.exception("Agent Hub の起動に失敗しました")

    async def _notify_interrupted(self, job: Job) -> None:
        adapter = self._adapters.get(job.msg.platform)
        if adapter is None or not self._allowed(job.msg):
            return
        try:
            await adapter.send(
                job.msg.channel_id,
                f"{adapter.mention(job.msg.principal)} タスク {job.id} は再起動で中断しました。"
                "必要なら、もう一度投入してください。",
                thread_id=job.msg.thread_id,
            )
        except Exception:
            logger.warning("中断の通知に失敗しました", exc_info=True)

    async def stop(self) -> None:
        """キュー(実行中は中断)、Adapter、MCP、LLM、DB の順に閉じる。何度呼んでもよい。"""
        if self._purge is not None:
            self._purge.cancel()
            await asyncio.wait([self._purge])
            self._purge = None
        while self._closers:
            close = self._closers.pop()
            try:
                await close()
            except Exception:
                logger.exception("終了処理に失敗しました")


_PR_SET_DUMPABLE = 4


def protect_process_memory() -> None:
    """同じユーザーの子プロセス(MCP サーバーなど)が、`/proc` から親の秘密を読めないようにする。

    Linux の `PR_SET_DUMPABLE` を 0 にする(コアダンプと、ptrace での接続もできなくなる)。
    """
    if sys.platform == "linux" and ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        logger.warning("プロセスの保護(PR_SET_DUMPABLE)に失敗しました")


async def build_app(loaded: LoadedConfig, adapters: Sequence[Adapter], **parts: Any) -> App:
    """`App.build` と同じ(テストや組み込みで、差し替える部品を `parts` に渡す)。"""
    return await App.build(loaded, adapters, **parts)


async def run_app(app: App) -> int:
    """SIGINT、SIGTERM、または restart まで動かし、正常に終了する。"""
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, app.stopping.set)
    start = asyncio.create_task(app.start())
    stopping = asyncio.create_task(app.stopping.wait())
    try:
        done, _ = await asyncio.wait((start, stopping), return_when=asyncio.FIRST_COMPLETED)
        if start in done:
            await start
            await stopping
        else:
            start.cancel()
            # `await start` は、外からの取り消しと区別できないので使わない
            await asyncio.wait((start,))
            if not start.cancelled():
                start.result()
    finally:
        if not start.done():
            if not start.cancelling():  # 起動の後片付けを、二重の取り消しで中断しない
                start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        stopping.cancel()
        await asyncio.gather(stopping, return_exceptions=True)
        await app.stop()
        for sig in signals:
            loop.remove_signal_handler(sig)
    # restart は、コンテナの再起動(restart: unless-stopped)に任せる
    return RESTART_EXIT_CODE if app.restart_requested else 0
