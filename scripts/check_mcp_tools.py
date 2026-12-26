#!/usr/bin/env python3
"""設定の MCP サーバーを起動し、公開ツールの一覧を記録(mcp-servers/tools.json)と突き合わせる。

MCP サーバーの版を上げて公開ツール(名前と引数名)が変わったら、ここで失敗する。
記録とレベル表(policy/tool_levels.yaml)を見直すこと。Docker イメージの中で実行する
(scripts/check_docker.sh)。

使い方:
    python check_mcp_tools.py --config CONFIG --record tools.json           # 突き合わせ
    python check_mcp_tools.py --config CONFIG --record tools.json --print   # 現在の一覧を出力
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from tsumugi.config.loader import load_config
from tsumugi.core.isolation import UserPaths
from tsumugi.core.mcp_manager import LaunchSpec, MCPManager, MCPSession, stdio_connector
from tsumugi.core.policy import load_tool_levels
from tsumugi.core.types import PrincipalId

# サーバー名 -> ツール名 -> 引数名
Tools = dict[str, dict[str, list[str]]]

_PRINCIPAL = PrincipalId("discord:0000000000000000003")


async def published_tools(config_path: Path) -> Tools:
    """MCPManager と同じ起動の経路で、公開ツールを(レベル表で絞らずに)集める。"""
    config = load_config(config_path).config
    found: Tools = {}

    @asynccontextmanager
    async def recording(spec: LaunchSpec) -> AsyncIterator[MCPSession]:
        async with stdio_connector(spec) as session:
            found[spec.name] = {
                t.name: sorted(t.parameters.get("properties", {}))
                for t in await session.list_tools()
            }
            yield session

    with tempfile.TemporaryDirectory() as tmp:
        manager = MCPManager(
            config.mcp,
            paths=UserPaths(Path(tmp)),
            levels=load_tool_levels(),
            run_dir=Path(tmp) / "run",
            connector=recording,
        )
        try:
            await manager.list_tools(_PRINCIPAL)
        finally:
            await manager.stop()
    return found


def differences(expected: Tools, actual: Tools) -> list[str]:
    problems: list[str] = []
    for server in sorted(expected.keys() | actual.keys()):
        if server not in actual:
            problems.append(f"{server}: 起動できないか、設定にありません")
            continue
        if server not in expected:
            problems.append(f"{server}: 記録にありません")
            continue
        old, new = expected[server], actual[server]
        problems += [f"{server}.{t}: 増えたツール" for t in sorted(new.keys() - old.keys())]
        problems += [f"{server}.{t}: なくなったツール" for t in sorted(old.keys() - new.keys())]
        problems += [
            f"{server}.{t}: 引数が変わりました {old[t]} -> {new[t]}"
            for t in sorted(old.keys() & new.keys())
            if old[t] != new[t]
        ]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--record", required=True, type=Path)
    parser.add_argument("--print", action="store_true", dest="print_only")
    args = parser.parse_args(argv)

    actual = asyncio.run(published_tools(args.config))
    if args.print_only:
        print(json.dumps(actual, indent=2, sort_keys=True))
        return 0
    expected: Tools = json.loads(args.record.read_text(encoding="utf-8"))
    problems = differences(expected, actual)
    for p in problems:
        print(p, file=sys.stderr)
    if problems:
        print(f"check_mcp_tools: {len(problems)} 件の違いがあります", file=sys.stderr)
        return 1
    print(f"check_mcp_tools: OK({', '.join(f'{s} {len(t)}' for s, t in sorted(actual.items()))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
