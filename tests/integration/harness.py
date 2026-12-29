"""App を FakeAdapter、FakeLLM、FakeMCP で組み立てる。外部には接続しない。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpcore

from tests.conftest import ALICE, BOB, CAROL, CHANNEL, DAVE, GUILD
from tests.fakes.adapter import WAIT_SEC, FakeAdapter, PendingApproval
from tests.fakes.llm import FakeLLM
from tests.fakes.mcp import FakeMCP
from tsumugi import app as assembly
from tsumugi.config.loader import LoadedConfig
from tsumugi.config.models import TsumugiConfig
from tsumugi.core.levels import FetchPolicy
from tsumugi.core.tools.fetch_guard import FetchTool
from tsumugi.core.types import Attachment, InboundMessage

SERVERS: dict[str, Any] = {
    "filesystem": {
        "scope": "per_user",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem@1.0.0", "${user_workspace}"],
    },
    "memory": {
        "scope": "per_user",
        "command": "mcp-server-memory",
        "env": {"MEMORY_FILE_PATH": "${user_memory_file}"},
    },
    "wikipedia": {"command": "wikipedia-mcp"},
    "fetch": {"runner": "builtin"},
}


def raw_config(data_dir: Path, profile: str = "lab") -> dict[str, Any]:
    return {
        "version": 1,
        "instance": {"name": "t", "profile": profile, "data_dir": str(data_dir)},
        "adapters": [
            {
                "type": "discord",
                "token_env": "T_TOKEN",
                "allowed_guilds": [GUILD],
                "allowed_channels": [CHANNEL],
                "allow_dm": True,
            }
        ],
        "auth": {
            "admins": [{"id": ALICE, "name": "alice"}, {"id": CAROL, "name": "carol"}],
            "members": [{"id": BOB, "name": "bob"}, {"id": DAVE, "name": "dave"}],
        },
        "llm": {
            "default_preset": "fast",
            "presets": {
                "fast": {"provider": "local", "model": "m-fast"},
                "vision": {"provider": "local", "model": "m-vision", "vision": True},
                "cloud": {"provider": "cloud", "model": "m-cloud", "cloud": True, "vision": True},
            },
            "providers": {
                "local": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"},
                "cloud": {"kind": "gemini", "api_key_env": "T_KEY"},
            },
        },
        "mcp": {"servers": SERVERS},
        "audit": {"hmac_key_env": "T_HMAC"},
    }


class NoNetwork(httpcore.AsyncNetworkBackend):
    async def connect_tcp(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise AssertionError("テストは外部に接続しない")


async def _resolve(host: str, port: int) -> list[str]:
    return ["192.0.2.1"]  # ドキュメント用の範囲(グローバルではないので、接続前に拒否される)


class Harness:
    def __init__(self, core: Any, adapter: FakeAdapter, local_llm: FakeLLM, cloud_llm: FakeLLM,
                 mcp: FakeMCP, data_dir: Path) -> None:  # fmt: skip
        self.core = core
        self.adapter = adapter
        self.local_llm = local_llm
        self.cloud_llm = cloud_llm
        self.mcp = mcp
        self.data_dir = data_dir
        self._count = 0

    def message(
        self,
        principal: str = BOB,
        text: str = "お願いします",
        command: str | None = "ai",
        args: dict[str, Any] | None = None,
        attachments: list[Attachment] | None = None,
        **extra: Any,
    ) -> InboundMessage:
        self._count += 1
        extra.setdefault("guild_id", GUILD)
        return InboundMessage(
            "discord",
            principal,
            CHANNEL,
            extra.pop("thread_id", None),
            f"m{self._count}",
            text,
            attachments=attachments or [],
            command=command,
            args=args or {},
            **extra,
        )

    async def send(self, principal: str = BOB, text: str = "お願いします", **kw: Any) -> None:
        async with asyncio.timeout(WAIT_SEC):
            await self.adapter.receive(self.message(principal, text, **kw))

    async def command(self, principal: str, command: str, **args: Any) -> str:
        await self.send(principal, "", command=command, args=args)
        return self.adapter.sent[-1][1]

    async def idle(self) -> None:
        async with asyncio.timeout(WAIT_SEC):
            await self.core.queue.join()

    async def ask(self, principal: str = BOB, text: str = "お願いします", **kw: Any) -> str:
        """投入して、終わるまで待ち、最後の回答を返す。"""
        await self.send(principal, text, **kw)
        await self.idle()
        return self.answers()[-1]

    def answers(self) -> list[str]:
        return [text for _, text in self.adapter.edits]

    def on_approval(self, who: str, *, approve: bool = True) -> None:
        async def click(pending: PendingApproval) -> None:
            pending.click(who, approve=approve)

        self.adapter.on_request = click

    async def rows(self, sql: str, *params: Any) -> list[Any]:
        return [tuple(r) for r in await self.core.store.fetchall(sql, params)]

    async def events(self) -> list[tuple[str, str | None]]:
        return await self.rows("SELECT event, status FROM audit_events ORDER BY id")


Factory = Callable[..., Awaitable[Harness]]


async def build(
    data_dir: Path,
    profile: str = "lab",
    *,
    change: Callable[[dict[str, Any]], None] | None = None,
    local: FakeLLM | None = None,
    cloud: FakeLLM | None = None,
    mcp: FakeMCP | None = None,
    start: bool = True,
    hub_backends: dict[str, Any] | None = None,
) -> Harness:
    raw = raw_config(data_dir, profile)
    if change is not None:
        change(raw)
    config = TsumugiConfig.model_validate(raw)
    loaded = LoadedConfig(config, data_dir / "config.yaml", env={"T_HMAC": "k" * 32})
    adapter = FakeAdapter()
    local, cloud, mcp = local or FakeLLM(), cloud or FakeLLM(), mcp or FakeMCP()
    fetch = FetchTool(FetchPolicy(["wikipedia.org"]), resolve=_resolve, backend=NoNetwork())
    core = await assembly.build_app(
        loaded,
        [adapter],
        providers={"local": local, "cloud": cloud},
        connector=mcp.connect,
        fetch=fetch,
        hub_backends=hub_backends,
    )
    if start:
        await core.start()
    return Harness(core, adapter, local, cloud, mcp, data_dir)
