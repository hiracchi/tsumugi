"""YAML の読み込み、環境変数の解決、起動時の検証(docs/DESIGN.md 3.4 節、3.5 節)。"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Self

import yaml
from pydantic import ValidationError

from tsumugi.config.models import TsumugiConfig
from tsumugi.core.audit import MIN_HMAC_KEY_BYTES


class ConfigError(Exception):
    """設定が不正で、起動を拒否すべきとき。`problems` に問題の一覧を持つ。"""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("設定が不正です:\n" + "\n".join(f"  - {p}" for p in problems))


@dataclass(frozen=True)
class LoadedConfig:
    config: TsumugiConfig
    path: Path
    warnings: list[str] = field(default_factory=list)
    # 解決済みの環境変数の値(秘密を含むので repr に出さない)
    env: dict[str, str] = field(default_factory=dict, repr=False)


def _format_validation_error(err: ValidationError) -> list[str]:
    out: list[str] = []
    for e in err.errors():
        loc = ".".join(str(x) for x in e["loc"]) or "(root)"
        out.append(f"{loc}: {e['msg']}")
    return out


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError([f"設定ファイルを読めません: {e.strerror or e}"]) from e
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError([f"YAML として読めません: {e}"]) from e
    if not isinstance(data, dict):
        raise ConfigError(["設定ファイルの最上位は、キーと値の組(マッピング)にしてください"])
    return data


def resolve_env(config: TsumugiConfig, environ: Mapping[str, str]) -> dict[str, str]:
    """設定が参照する環境変数の値を解決する。

    未設定または空のものがある場合と、監査の HMAC 鍵が短すぎる場合は ConfigError(値は出さない)。
    """
    missing = [n for n in config.env_refs() if not environ.get(n)]
    if missing:
        raise ConfigError([f"環境変数 {n} が未設定です" for n in missing])
    hmac_env = config.audit.hmac_key_env
    if len(environ[hmac_env].encode("utf-8", "surrogateescape")) < MIN_HMAC_KEY_BYTES:
        raise ConfigError(
            [f"環境変数 {hmac_env} の値(HMAC 鍵)は {MIN_HMAC_KEY_BYTES} バイト以上にしてください"]
        )
    return {n: environ[n] for n in config.env_refs()}


def _git_run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return None


def check_file_hygiene(path: Path, *, label: str) -> list[str]:
    """設定ファイルや `.env` の置き場所とパーミッションを検査し、警告を返す(3.5 節)。"""
    warnings: list[str] = []
    resolved = path.resolve()
    mode = stat.S_IMODE(resolved.stat().st_mode)
    if mode & 0o027:
        warnings.append(
            f"{label} のパーミッションが {mode:04o} です。0600 または 0640 にしてください"
            "(所有者以外に読み書きできる状態です)"
        )
    top = _git_run(["rev-parse", "--show-toplevel"], resolved.parent)
    if top is not None and top.returncode == 0:
        warnings.append(
            f"{label} が git の作業ツリーの中にあります。リポジトリの外に置いてください"
        )
        tracked = _git_run(["ls-files", "--error-unmatch", resolved.name], resolved.parent)
        if tracked is not None and tracked.returncode == 0:
            warnings.append(f"{label} が git で追跡されています。履歴から取り除いてください")
    return warnings


# 実行時にパッケージを取得して起動するコマンド。直接の版を指定しても、依存の版は固定されない
_DOWNLOADING_COMMANDS = frozenset({"npx", "uvx"})


def collect_warnings(config: TsumugiConfig) -> list[str]:
    warnings: list[str] = []
    if not config.approval.allow_self_approval and len(config.auth.admins) == 1:
        warnings.append(
            "allow_self_approval: false で admin が 1 人だけです"
            "(その admin 自身の L3 は常に拒否されます)"
        )
    for name, server in config.mcp.servers.items():
        if server.command in _DOWNLOADING_COMMANDS:
            warnings.append(
                f"MCP サーバー {name!r} のバージョンが固定されていません({server.command} は"
                "実行時にダウンロードします。Docker イメージにはありません)"
            )
    if config.hub is not None and config.hub.enabled:
        warnings.append(
            "hub.enabled: true ですが、Hub の接続先(Orca)はまだ実装されていないため、"
            "セッションは開始できません"
        )
    return warnings


def load_config(
    path: str | os.PathLike[str],
    environ: Mapping[str, str] | None = None,
    *,
    env_file: str | os.PathLike[str] | None = None,
) -> LoadedConfig:
    """設定ファイルを読み込んで検証する。不正なら ConfigError(起動を拒否する)。

    `environ` を省略すると `os.environ` を使う。`env_file` は、置き場所とパーミッションの
    警告のためだけに使う(中身は読まない)。CLI は `.env` を読まず、その場所も知らないので
    渡さない(Compose では `.env` がコンテナから見えない)。
    """
    cfg_path = Path(path)
    raw = _read_yaml(cfg_path)
    try:
        config = TsumugiConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(_format_validation_error(e)) from e
    env = resolve_env(config, os.environ if environ is None else environ)

    warnings = collect_warnings(config)
    warnings += check_file_hygiene(cfg_path, label="設定ファイル")
    if env_file is not None and Path(env_file).exists():
        warnings += check_file_hygiene(Path(env_file), label=".env ファイル")
    return LoadedConfig(config=config, path=cfg_path, warnings=warnings, env=env)


class DataDirLock:
    """同じ data_dir を使う別プロセスを検出するための排他ロック(flock)。"""

    LOCK_NAME = ".tsumugi.lock"

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / self.LOCK_NAME
        self._fh: IO[str] | None = None

    def acquire(self) -> Self:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = self._path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            fh.close()
            raise ConfigError(
                [f"data_dir が別のプロセスで使われています: {self._path.parent}"]
            ) from e
        self._fh = fh
        return self

    def release(self) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
