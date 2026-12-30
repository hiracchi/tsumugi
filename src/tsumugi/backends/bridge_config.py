"""ブリッジの設定。bot の設定とは別のファイルで、ホストだけが持つ(docs/AGENT_HUB.md 5.3 節)。

作業場所のキーと実パスの対応は、ここにだけ書く。
"""

from __future__ import annotations

import stat
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
    model_validator,
)

from tsumugi.backends import wire
from tsumugi.config.loader import ConfigError


class OrcaConfig(BaseModel):
    """Orca で Claude Code を動かすときの固定値。権限モードや追加の引数は、指定できない。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cli: Path  # orca の実行ファイル
    claude: Path  # claude の実行ファイル
    model: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
    # 端末のタブを置く Orca の作業場所
    worktree: Annotated[str, StringConstraints(pattern=r"^(path:/[^\n]+|id:[A-Za-z0-9:/._-]+)$")]
    # エージェントに読み書きさせない場所(トークンの環境ファイルなど)
    protected_paths: list[Path] = Field(default_factory=list)
    # True にすると、エージェントにシェル(Bash と Monitor)を使わせる
    allow_shell: StrictBool = False


class BridgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    socket: Path
    # ソケットの所有グループ。コンテナのプロセスのグループ(10001)を指定する
    socket_gid: Annotated[int, Field(ge=0)]
    state_dir: Path
    token_env: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
    workspaces: dict[wire.WorkspaceKey, Path] = Field(min_length=1)
    max_sessions: int = Field(default=2, ge=1, le=8)
    orca: OrcaConfig | None = None

    @model_validator(mode="after")
    def _check_paths(self) -> Self:
        for name, path in (("socket", self.socket), ("state_dir", self.state_dir)):
            if not path.is_absolute():
                raise ValueError(f"{name} は絶対パスで指定してください")
        for key, path in self.workspaces.items():
            if not path.is_absolute():
                raise ValueError(f"workspaces.{key} は絶対パスで指定してください")
        # 状態とログは、コンテナに見せるディレクトリの外に置く
        if self.state_dir.resolve().is_relative_to(self.socket.parent.resolve()):
            raise ValueError("state_dir は、ソケットのディレクトリの外にしてください")
        # 作業場所の中のエージェントが、ブリッジの台帳やソケットを書き換えられないようにする
        guarded = [self.state_dir, self.socket.parent]
        if self.orca is not None:
            for path in (self.orca.cli, self.orca.claude, *self.orca.protected_paths):
                if not path.is_absolute():
                    raise ValueError("orca のパスは絶対パスで指定してください")
            guarded += self.orca.protected_paths
        for key, path in self.workspaces.items():
            _require_separate(path, tuple(guarded), f"workspaces.{key}")
        return self


def _require_separate(workspace: Path, others: tuple[Path, ...], label: str) -> None:
    resolved = workspace.resolve()
    for other in others:
        target = other.resolve()
        if target.is_relative_to(resolved) or resolved.is_relative_to(target):
            raise ValueError(
                f"{label} は、ブリッジの設定、状態、ソケットと重ならない場所にしてください"
            )


@dataclass(frozen=True)
class LoadedBridgeConfig:
    config: BridgeConfig
    token: bytes = field(repr=False)


def load_bridge_config(path: Path, environ: MutableMapping[str, str]) -> LoadedBridgeConfig:
    """設定を読み、トークンを取り出す。取り出したトークンは、環境変数から消す。"""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError([f"設定ファイルを読めません: {e.strerror or e}"]) from e
    except yaml.YAMLError as e:
        raise ConfigError(["YAML として読めません"]) from e
    if mode & 0o022:
        raise ConfigError(["設定ファイルは、所有者以外が書けない権限にしてください"])
    try:
        config = BridgeConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(
            [
                f"{'.'.join(str(x) for x in err['loc']) or '(root)'}: {err['msg']}"
                for err in e.errors()
            ]
        ) from e
    for key, workspace in config.workspaces.items():
        try:
            _require_separate(workspace, (path,), f"workspaces.{key}")
        except ValueError as e:
            raise ConfigError([str(e)]) from e
    missing = [k for k, p in config.workspaces.items() if not p.is_dir()]
    if missing:
        raise ConfigError([f"workspaces.{k} のディレクトリがありません" for k in missing])
    # 子プロセス(外部エージェントの CLI)に引き継がせない
    token = environ.pop(config.token_env, "").encode("utf-8", "surrogateescape")
    if len(token) < wire.MIN_TOKEN_BYTES:
        name, size = config.token_env, wire.MIN_TOKEN_BYTES
        raise ConfigError([f"環境変数 {name} のトークンは {size} バイト以上にしてください"])
    return LoadedBridgeConfig(config, token)


__all__ = ["BridgeConfig", "LoadedBridgeConfig", "load_bridge_config"]
