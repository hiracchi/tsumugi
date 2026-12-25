from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import ALICE, BOB, CHANNEL, GUILD, STRANGER, Env
from tsumugi.core.types import InboundMessage


def message(principal: str = BOB, **kw: Any) -> InboundMessage:
    values: dict[str, Any] = {
        "platform": "discord",
        "principal": principal,
        "channel_id": CHANNEL,
        "thread_id": None,
        "message_id": "1",
        "text": "こんにちは",
        "guild_id": GUILD,
    }
    values.update(kw)
    return InboundMessage(**values)


async def test_member_and_admin_allowed(env: Env) -> None:
    assert env.auth.check_access(message(BOB)).role == "member"
    assert env.auth.check_access(message(ALICE)).role == "admin"
    assert (await env.auth.authorize(message())).allowed
    assert await env.events() == []


@pytest.mark.parametrize(
    "msg",
    [
        message(STRANGER),
        message(channel_id="0000000000000000008"),
        message(guild_id="0000000000000000008"),
        message(guild_id=None),  # DM でもサーバーでもない
        message(is_dm=True, guild_id=None),  # DM は不可の設定
        message(platform="slack"),
        message("slack:U1"),
        message("discord:0000000000000000004\n"),
    ],
)
async def test_denied_is_audited(env: Env, msg: InboundMessage) -> None:
    assert not (await env.auth.authorize(msg)).allowed
    assert await env.events() == [("access_denied", "denied")]
    row = await env.store.fetchone("SELECT detail_json FROM audit_events")
    assert row is not None
    assert "こんにちは" not in row["detail_json"]


async def test_dm_allowed_only_when_configured(make_env: Callable[..., Any]) -> None:
    env: Env = await make_env("personal")
    env.auth._adapters = (env.config.adapters[0].model_copy(update={"allow_dm": True}),)
    assert env.auth.check_access(message(is_dm=True, guild_id=None)).allowed
    assert not env.auth.check_access(message(is_dm=True)).allowed  # guild_id と矛盾


@pytest.mark.parametrize(
    ("role", "command", "args", "expected"),
    [
        ("member", "ai", {}, True),
        ("member", "queue", {}, True),
        ("member", "model", {}, True),
        ("member", "model", {"preset": "heavy"}, False),
        ("admin", "model", {"preset": "heavy"}, True),
        ("member", "kill", {}, False),
        ("member", "bodylog", {}, False),
        ("member", "audit", {}, False),
        ("member", "restart", {}, False),
        ("admin", "restart", {}, True),
        ("admin", "unknown", {}, False),
        ("guest", "ai", {}, False),
    ],
)
async def test_command_permissions(
    env: Env, role: str, command: str, args: dict[str, Any], expected: bool
) -> None:
    assert env.auth.check_command(role, command, args) is expected


async def test_member_admin_command_is_audited(env: Env) -> None:
    result = await env.auth.authorize(message(command="bodylog"))
    assert not result.allowed
    assert await env.events() == [("access_denied", "denied")]
