"""core の部品を組み立てる共通のフィクスチャ。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.adapter import FakeAdapter, PendingApproval
from tsumugi.config.models import TsumugiConfig
from tsumugi.core.approval import ApprovalService
from tsumugi.core.audit import AuditLog
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.gate import ToolGate
from tsumugi.core.isolation import UserPaths
from tsumugi.core.policy import load_tool_levels
from tsumugi.core.store import Store
from tsumugi.core.types import ToolCall, ToolContext, ToolResult

ALICE = "discord:0000000000000000003"  # admin
CAROL = "discord:0000000000000000005"  # admin
BOB = "discord:0000000000000000004"  # member
DAVE = "discord:0000000000000000006"  # member
STRANGER = "discord:0000000000000000009"  # 許可されていない
GUILD = "0000000000000000001"
CHANNEL = "0000000000000000002"


def make_config(tmp_path: Path, profile: str = "lab") -> TsumugiConfig:
    return TsumugiConfig.model_validate(
        {
            "version": 1,
            "instance": {"name": "t", "profile": profile, "data_dir": str(tmp_path)},
            "adapters": [
                {
                    "type": "discord",
                    "token_env": "T_TOKEN",
                    "allowed_guilds": [GUILD],
                    "allowed_channels": [CHANNEL],
                }
            ],
            "auth": {
                "admins": [{"id": ALICE, "name": "alice"}, {"id": CAROL, "name": "carol"}],
                "members": [{"id": BOB, "name": "bob"}, {"id": DAVE, "name": "dave"}],
            },
            "llm": {
                "default_preset": "fast",
                "presets": {"fast": {"provider": "p", "model": "m"}},
                "providers": {"p": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"}},
            },
            "audit": {"hmac_key_env": "T_HMAC"},
        }
    )


class Executor:
    """実行されたツール呼び出しを記録する(MCPManager の代わり)。"""

    def __init__(self) -> None:
        self.calls: list[ToolCall] = []
        self.result = ToolResult("ok")
        self.error: Exception | None = None

    async def __call__(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        if self.error is not None:
            raise self.error
        return self.result


class Env:
    def __init__(self, data_dir: Path, config: TsumugiConfig, store: Store) -> None:
        self.config = config
        self.store = store
        self.audit = AuditLog(store, instance="t", hmac_key=b"k" * 32)
        self.auth = Authorizer(config, audit=self.audit)
        self.paths = UserPaths(data_dir)
        self.adapter = FakeAdapter()
        self.executor = Executor()
        self.levels = load_tool_levels()
        self.bodylog: BodyLog
        self.approvals: ApprovalService
        self.gate: ToolGate

    def build(self, **options: Any) -> None:
        options.setdefault("timeout_sec", 5)
        self.approvals = ApprovalService(
            self.store,
            self.audit,
            self.auth,
            allow_self_approval=self.config.approval.allow_self_approval,
            **options,
        )
        self.gate = ToolGate(
            levels=self.levels,
            approvals=self.approvals,
            audit=self.audit,
            bodylog=self.bodylog,
            authorizer=self.auth,
            paths=self.paths,
        )

    def context(self, requester: str = BOB, task_id: str = "t1", **kw: Any) -> ToolContext:
        kw.setdefault("is_dm", False)
        return ToolContext(
            task_id=task_id, requester=requester, platform="discord", channel_id=CHANNEL, **kw
        )

    def call(self, name: str, **arguments: Any) -> ToolCall:
        return ToolCall(name.partition(".")[0], name, arguments)

    async def run(self, call: ToolCall, requester: str = BOB) -> Any:
        return await self.gate.run(call, self.context(requester), self.adapter, self.executor)

    def auto_click(self, who: str, *, approve: bool = True) -> None:
        async def click(pending: PendingApproval) -> None:
            pending.click(who, approve=approve)

        self.adapter.on_request = click

    async def events(self) -> list[tuple[str, str | None]]:
        rows = await self.store.fetchall("SELECT event, status FROM audit_events ORDER BY id")
        return [(r["event"], r["status"]) for r in rows]


@pytest.fixture
async def make_env(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    opened: list[Env] = []

    async def factory(profile: str = "lab", *, data_dir: Path | None = None, **options: Any) -> Env:
        root = data_dir or tmp_path / "data"
        config = make_config(root, profile)
        store = await Store.open(root / "tsumugi.db")
        env = Env(root, config, store)
        env.bodylog = await BodyLog.open(root, audit=env.audit, is_admin=env.auth.is_admin)
        env.build(**options)
        opened.append(env)
        return env

    yield factory
    for env in opened:
        await env.bodylog.close()
        await env.store.close()


@pytest.fixture
async def env(make_env: Callable[..., Any]) -> Env:
    result: Env = await make_env()
    return result
