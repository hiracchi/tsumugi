"""policy/ の読み込みと、設定との突き合わせ(docs/DESIGN.md 3.4 節、5.3 節)。"""

from __future__ import annotations

import re
from pathlib import Path

from tsumugi.config.loader import ConfigError
from tsumugi.config.models import MCPServerConfig, TsumugiConfig
from tsumugi.core.levels import PolicyError, ToolLevels

TOOL_LEVELS_FILE = "tool_levels.yaml"
FETCH_ALLOWLIST_FILE = "fetch_allowlist.yaml"
IMAGE_POLICY_DIR = Path("/app/policy")  # Dockerfile がコピーする場所

# 分離が必要なサーバー。設定で shared にすることはできない
_PER_USER_SERVERS = ("filesystem", "memory", "code-interpreter")
_PLACEHOLDERS = ("${user_workspace}", "${user_memory_file}")
_FILESYSTEM_PACKAGE = "@modelcontextprotocol/server-filesystem"
_FILESYSTEM_SPEC_RE = re.compile(re.escape(_FILESYSTEM_PACKAGE) + r"(@[0-9A-Za-z][0-9A-Za-z._-]*)?")
_NPX_OPTIONS = frozenset({"-y", "--yes"})


def default_policy_dir() -> Path:
    """ソースの作業ツリーの policy/、なければイメージ内の policy/。

    表は全インスタンス共通なので、設定や環境変数では差し替えられないようにする。
    """
    here = Path(__file__).resolve()
    source_root = here.parents[3]
    if here.parents[2].name == "src" and (source_root / "policy").is_dir():
        return source_root / "policy"
    return IMAGE_POLICY_DIR


def load_tool_levels(policy_dir: Path | None = None) -> ToolLevels:
    directory = default_policy_dir() if policy_dir is None else policy_dir
    try:
        return ToolLevels.load(directory / TOOL_LEVELS_FILE, directory / FETCH_ALLOWLIST_FILE)
    except PolicyError as e:
        raise ConfigError([f"policy が不正です: {e}"]) from e


def _only_workspace(server: MCPServerConfig) -> bool:
    """filesystem サーバーの引数が、決まった形だけか。

    ほかの引数は、許可ディレクトリの追加になりうるので、すべて拒否する。
    """
    args = list(server.args)
    if server.command == "npx":
        # オプションはパッケージ名の前だけ(後ろに書くと、ディレクトリとして渡る)
        while args and args[0] in _NPX_OPTIONS:
            args.pop(0)
        if not args or not _FILESYSTEM_SPEC_RE.fullmatch(args.pop(0)):
            return False
    elif server.command != "mcp-server-filesystem":
        return False
    return args == ["${user_workspace}"]


def _isolation_problems(name: str, server: MCPServerConfig) -> list[str]:
    problems: list[str] = []
    label = f"mcp.servers.{name}"
    values = [*server.args, *server.env.values()]
    if server.scope != "per_user":
        if name in _PER_USER_SERVERS:
            problems.append(f"{label}: scope: per_user にしてください")
        if any(p in v for v in values for p in _PLACEHOLDERS):
            problems.append(f"{label}: ユーザー別のパスは scope: per_user でだけ使えます")
    if name == "filesystem" and not _only_workspace(server):
        problems.append(
            f"{label}: 許可ディレクトリは ${{user_workspace}} だけにしてください"
            f"(`npx -y {_FILESYSTEM_PACKAGE} ${{user_workspace}}` の形)"
        )
    if name == "memory" and server.env.get("MEMORY_FILE_PATH") != "${user_memory_file}":
        problems.append(f"{label}: env.MEMORY_FILE_PATH は ${{user_memory_file}} にしてください")
    if name == "code-interpreter" and server.runner != "sandbox":
        problems.append(f"{label}: runner: sandbox で実行してください")
    if name == "fetch" and server.runner != "builtin":
        # MCP の fetch サーバーはリダイレクトと名前解決を検査できないので、使わない
        problems.append(f"{label}: runner: builtin にしてください(内蔵の fetch を使います)")
    if server.runner == "builtin" and name != "fetch":
        problems.append(f"{label}: runner: builtin は fetch だけで使えます")
    if name == "sysinfo":
        problems.append(f"{label}: sysinfo は内蔵ツールなので、設定に書けません")
    return problems


def check_mcp_config(config: TsumugiConfig, levels: ToolLevels) -> None:
    """mcp.servers を、レベル表と分離の仕組みに突き合わせる。問題があれば起動を拒否する。"""
    usable = levels.usable_servers()
    problems: list[str] = []
    for name, server in config.mcp.servers.items():
        if name not in usable:
            problems.append(
                f"mcp.servers.{name}: レベル表に使えるツールが 1 つもありません({TOOL_LEVELS_FILE})"
            )
        problems += _isolation_problems(name, server)
    if problems:
        raise ConfigError(problems)
