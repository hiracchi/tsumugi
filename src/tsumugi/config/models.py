"""設定の pydantic モデル(docs/DESIGN.md 3.2〜3.4 節)。

秘密情報は設定に書かず、環境変数名(`*_env`)で参照する。環境変数の値の解決は loader が行う。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

from tsumugi.config.profiles import Profile, apply_profile_defaults
from tsumugi.core.types import is_valid_principal

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

EnvName = Annotated[str, StringConstraints(pattern=_ENV_NAME_RE.pattern)]
InstanceName = Annotated[str, StringConstraints(pattern=_INSTANCE_NAME_RE.pattern)]


class _Base(BaseModel):
    # 未知のキーは typo の可能性が高いので拒否する
    model_config = ConfigDict(extra="forbid", frozen=True)


class InstanceSection(_Base):
    name: InstanceName
    profile: Profile
    data_dir: Path
    command_name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")] = "tg"


class DiscordAdapterConfig(_Base):
    type: Literal["discord"]
    token_env: EnvName
    allowed_guilds: list[str] = Field(default_factory=list)
    allowed_channels: list[str] = Field(default_factory=list)
    allow_dm: bool = False

    @model_validator(mode="after")
    def _check_ids(self) -> Self:
        for field in ("allowed_guilds", "allowed_channels"):
            if any(re.fullmatch(r"[0-9]{1,20}", value) is None for value in getattr(self, field)):
                raise ValueError(f"adapters の {field} は数字の ID で指定してください")
        return self


class PrincipalEntry(_Base):
    id: str  # "discord:123" のような基盤名付きの文字列
    name: str

    @model_validator(mode="after")
    def _check_id(self) -> Self:
        if not is_valid_principal(self.id):
            raise ValueError(f"主体 ID は `<基盤>:<ID>` の形式で書いてください: {self.id!r}")
        return self


class AuthConfig(_Base):
    admins: list[PrincipalEntry] = Field(default_factory=list)
    members: list[PrincipalEntry] = Field(default_factory=list)
    # 許可していない人への応答(4.1 節)。silent は何も返さない
    deny_response: Literal["silent", "reply"] = "silent"


class ApprovalConfig(_Base):
    allow_self_approval: bool
    timeout_sec: int = Field(default=300, gt=0)
    max_awaiting: int = Field(default=5, ge=0)


class PresetConfig(_Base):
    provider: str
    model: str
    cloud: bool = False
    vision: bool = False
    timeout_sec: float | None = Field(default=None, gt=0)


class ProviderConfig(_Base):
    kind: Literal["openai_compat", "gemini"]
    base_url: str | None = None
    api_key_env: EnvName | None = None

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind == "openai_compat" and not self.base_url:
            raise ValueError("kind: openai_compat には base_url が必要です")
        if self.kind == "gemini" and not self.api_key_env:
            raise ValueError("kind: gemini には api_key_env が必要です")
        return self


class LLMConfig(_Base):
    default_preset: str
    presets: dict[str, PresetConfig]
    providers: dict[str, ProviderConfig]
    cloud_requires_admin_approval: bool
    allow_cloud_fallback: bool
    # 自動フォールバックの行き先。指定がなければ、フォールバックしない
    fallback_preset: str | None = None

    @model_validator(mode="after")
    def _check_refs(self) -> Self:
        if self.default_preset not in self.presets:
            raise ValueError(f"default_preset {self.default_preset!r} が presets にありません")
        for name, preset in self.presets.items():
            if preset.provider not in self.providers:
                raise ValueError(
                    f"preset {name!r} の provider {preset.provider!r} が providers にありません"
                )
        for name, preset in self.presets.items():
            # 付け忘れると、admin の承認なしに外部へ送ってしまう
            if self.providers[preset.provider].kind == "gemini" and not preset.cloud:
                raise ValueError(
                    f"preset {name!r}: gemini のプリセットは cloud: true にしてください"
                )
        if self.fallback_preset is not None:
            fallback = self.presets.get(self.fallback_preset)
            if fallback is None or not fallback.cloud:
                raise ValueError("fallback_preset は、presets の cloud: true のものにしてください")
            if not self.allow_cloud_fallback:
                raise ValueError("fallback_preset は allow_cloud_fallback: true でだけ使えます")
        return self


class MCPServerConfig(_Base):
    scope: Literal["shared", "per_user"] = "shared"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    # sandbox: コンテナ内で実行(M3)。builtin: tsumugi 内蔵の実装を使う(fetch)
    runner: Literal["sandbox", "builtin"] | None = None

    @model_validator(mode="after")
    def _check_launch(self) -> Self:
        if (self.command is None) == (self.runner is None):
            raise ValueError("command と runner のどちらか一方だけを指定してください")
        return self


class MCPConfig(_Base):
    servers: dict[str, MCPServerConfig] = Field(default_factory=dict)
    idle_timeout_sec: int = Field(default=900, gt=0)  # ユーザー別プロセスの休止時の停止
    max_user_processes: int = Field(default=16, ge=1)
    start_timeout_sec: int = Field(default=120, gt=0)
    call_timeout_sec: int = Field(default=120, gt=0)


class AgentConfig(_Base):
    max_iterations: int = Field(default=10, ge=1, le=50)  # LLM の最大反復回数


class QueueConfig(_Base):
    max_concurrent: int = Field(default=1, ge=1)
    max_pending_per_user: int = Field(default=3, ge=1)
    task_timeout_sec: int = Field(default=1800, gt=0)


class HistoryConfig(_Base):
    isolation: Literal["user", "user_thread"]
    limit: int = Field(default=20, ge=1)


class AttachmentsConfig(_Base):
    max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    extra_extensions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_ext(self) -> Self:
        for ext in self.extra_extensions:
            if not re.fullmatch(r"\.[A-Za-z0-9]+", ext):
                raise ValueError(f"拡張子は `.log` のように書いてください: {ext!r}")
        return self


class AuditConfig(_Base):
    retain_days: int = Field(default=365, ge=1)
    hmac_key_env: EnvName


class BodyLogConfig(_Base):
    retain_days: int = Field(default=90, ge=1)
    notify_members: bool


class HubBridgeConfig(_Base):
    socket: Path
    token_env: EnvName

    @model_validator(mode="after")
    def _check_socket(self) -> Self:
        if not self.socket.is_absolute():
            raise ValueError("hub.bridge.socket は絶対パスで指定してください")
        return self


class HubDeviceAPIConfig(_Base):
    enabled: bool = False

    @model_validator(mode="after")
    def _check_not_implemented(self) -> Self:
        if self.enabled:
            raise ValueError("hub.device_api はまだ実装していません")
        return self


class HubConfig(_Base):
    enabled: bool = False
    max_sessions: int = Field(default=2, ge=1, le=8)
    bridge: HubBridgeConfig | None = None
    workspaces: list[str] = Field(default_factory=list)
    device_api: HubDeviceAPIConfig = Field(default_factory=HubDeviceAPIConfig)

    @model_validator(mode="after")
    def _check_hub(self) -> Self:
        for ws in self.workspaces:
            if _INSTANCE_NAME_RE.fullmatch(ws) is None:
                raise ValueError(
                    "hub.workspaces のキー名は英数字・ハイフン・アンダースコアで"
                    f"指定してください: {ws!r}"
                )
        if len(self.workspaces) != len(set(self.workspaces)):
            raise ValueError("hub.workspaces のキー名が重複しています")
        if self.enabled:
            if self.bridge is None:
                raise ValueError("hub.enabled: true には hub.bridge が必要です")
            if not self.workspaces:
                raise ValueError(
                    "hub.enabled: true には hub.workspaces を 1 個以上指定してください"
                )
        return self


class TsumugiConfig(_Base):
    """1 インスタンス分の設定全体。"""

    version: Literal[1]
    instance: InstanceSection
    adapters: list[DiscordAdapterConfig] = Field(min_length=1)
    auth: AuthConfig
    approval: ApprovalConfig
    llm: LLMConfig
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    queue: QueueConfig = Field(default_factory=QueueConfig)
    history: HistoryConfig
    agent: AgentConfig = Field(default_factory=AgentConfig)
    attachments: AttachmentsConfig = Field(default_factory=AttachmentsConfig)
    audit: AuditConfig
    bodylog: BodyLogConfig
    hub: HubConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def _apply_profile(cls, data: Any) -> Any:
        """validation の前に、profile の既定値を補う(明示された値が優先)。"""
        if isinstance(data, dict):
            return apply_profile_defaults(data)
        return data

    @model_validator(mode="after")
    def _check_policy(self) -> Self:
        types = [adapter.type for adapter in self.adapters]
        if len(types) != len(set(types)):
            raise ValueError("adapters の type が重複しています")
        if not self.auth.admins:
            raise ValueError("auth.admins が 0 人です。admin を 1 人以上指定してください")
        ids = [p.id for p in (*self.auth.admins, *self.auth.members)]
        if len(ids) != len(set(ids)):
            raise ValueError("auth の admins と members で、同じ ID が重複しています")
        if self.instance.profile == "lab":
            if self.llm.allow_cloud_fallback:
                raise ValueError("profile: lab では llm.allow_cloud_fallback: true にできません")
            if self.approval.allow_self_approval:
                raise ValueError(
                    "profile: lab では approval.allow_self_approval: true にできません"
                )
        if self.instance.profile != "personal" and (
            "hub" in self.model_fields_set or self.hub is not None
        ):
            raise ValueError(f"profile: {self.instance.profile} では hub の節を指定できません")
        return self

    @model_serializer(mode="wrap")
    def _serialize_model(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # 未指定の hub が model_dump() で `hub: None` になり再検証で拒否されるのを防ぐ
        data: dict[str, Any] = handler(self)
        if self.hub is None and "hub" not in self.model_fields_set:
            data.pop("hub", None)
        return data

    def env_refs(self) -> list[str]:
        """設定が参照している環境変数名の一覧(重複なし、出現順)。"""
        names: list[str] = [a.token_env for a in self.adapters]
        names += [p.api_key_env for p in self.llm.providers.values() if p.api_key_env]
        names.append(self.audit.hmac_key_env)
        if self.hub is not None and self.hub.enabled and self.hub.bridge is not None:
            names.append(self.hub.bridge.token_env)
        return list(dict.fromkeys(names))
