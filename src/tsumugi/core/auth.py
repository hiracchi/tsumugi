"""認可: 許可ユーザー、チャンネル、ロール、コマンドの権限(docs/DESIGN.md 4.1 節、6.3 節)。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from tsumugi.config.models import TsumugiConfig
from tsumugi.core.audit import AuditLog, mask_secrets
from tsumugi.core.types import InboundMessage, PrincipalId, is_valid_principal

Role = Literal["admin", "member"]

# 一覧にないコマンドは拒否する
_MEMBER_COMMANDS = frozenset({"ai", "queue", "cancel", "defer", "history", "model"})
_ADMIN_COMMANDS = frozenset({"kill", "bodylog", "audit", "restart"})


@dataclass(frozen=True)
class AccessResult:
    allowed: bool
    role: Role | None
    reason: str | None = None


class Authorizer:
    def __init__(self, config: TsumugiConfig, *, audit: AuditLog) -> None:
        self._audit = audit
        self._adapters = tuple(config.adapters)
        self._admins = {p.id: p.name for p in config.auth.admins}
        self._members = {p.id: p.name for p in config.auth.members}
        invalid = [i for i in (*self._admins, *self._members) if not is_valid_principal(i)]
        if invalid:
            raise ValueError(f"主体 ID の形式が不正です: {invalid!r}")

    def admins(self) -> frozenset[PrincipalId]:
        return frozenset(self._admins)

    def role_of(self, principal: PrincipalId) -> Role | None:
        if principal in self._admins:
            return "admin"
        if principal in self._members:
            return "member"
        return None

    def is_admin(self, principal: PrincipalId) -> bool:
        return principal in self._admins

    def name_of(self, principal: PrincipalId) -> str | None:
        """監査の表示用の名前。"""
        return self._admins.get(principal) or self._members.get(principal)

    def _check_channel(self, msg: InboundMessage) -> str | None:
        adapters = [a for a in self._adapters if a.type == msg.platform]
        if not adapters:
            return "設定にない基盤"
        for a in adapters:
            if msg.is_dm:
                if a.allow_dm and msg.guild_id is None:
                    return None
            elif (
                msg.guild_id is not None
                and msg.guild_id in a.allowed_guilds
                and msg.channel_id in a.allowed_channels
            ):
                return None
        return "DM は許可されていません" if msg.is_dm else "許可されていないチャンネル"

    def check_access(self, msg: InboundMessage) -> AccessResult:
        """① 基盤とチャンネル → ② ユーザーの許可、の順に判定する。"""
        reason = self._check_channel(msg)
        if reason is not None:
            return AccessResult(False, None, reason)
        if not msg.principal.startswith(f"{msg.platform}:"):
            return AccessResult(False, None, "主体と基盤が一致しない")
        role = self.role_of(msg.principal)
        if role is None:
            return AccessResult(False, None, "許可されていないユーザー")
        return AccessResult(True, role)

    def check_command(self, role: str, command: str, args: Mapping[str, Any] | None = None) -> bool:
        if role not in ("admin", "member"):
            return False
        # model は、確認は member、変更(引数あり)は admin
        if command in _ADMIN_COMMANDS or (command == "model" and args):
            return role == "admin"
        return command in _MEMBER_COMMANDS

    async def authorize(self, msg: InboundMessage) -> AccessResult:
        """アクセスとコマンド権限をまとめて判定し、拒否は監査に残す。"""
        result = self.check_access(msg)
        command = msg.command or "ai"
        if (
            result.allowed
            and result.role is not None
            and not self.check_command(result.role, command, msg.args)
        ):
            result = AccessResult(False, result.role, "コマンドの権限がない")
        if not result.allowed:
            await self._audit.record(
                "access_denied",
                principal=msg.principal,
                name=self.name_of(msg.principal),
                platform=msg.platform,
                channel_id=msg.channel_id,
                status="denied",
                plain={"reason": result.reason, "command": mask_secrets(command)[:32]},
                hashed={"text": msg.text},
            )
        return result
