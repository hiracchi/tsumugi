"""イメージに入れる MCP サーバーの版の固定と、公開ツールの記録(mcp-servers/)の整合。"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from scripts.check_mcp_tools import Tools, differences

from tsumugi.core.policy import load_tool_levels

ROOT = Path(__file__).parents[2]
RECORD: Tools = json.loads((ROOT / "mcp-servers" / "tools.json").read_text(encoding="utf-8"))
LEVELS = load_tool_levels()
# Dockerfile が /opt/mcp/bin に置く実行ファイル
IMAGE_COMMANDS = {
    "filesystem": "mcp-server-filesystem",
    "memory": "mcp-server-memory",
    "wikipedia": "wikipedia-mcp",
    "duckduckgo": "duckduckgo-mcp-server",
}


def test_direct_versions_are_exact() -> None:
    package = json.loads((ROOT / "mcp-servers/node/package.json").read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "mcp-servers/python/pyproject.toml").read_text("utf-8"))
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in package["dependencies"].values())
    assert all(re.fullmatch(r"[\w.-]+==[\w.]+", d) for d in project["project"]["dependencies"])


def test_new_releases_are_held_for_a_week() -> None:
    project = tomllib.loads((ROOT / "mcp-servers/python/pyproject.toml").read_text("utf-8"))
    assert project["tool"]["uv"]["exclude-newer"] == "7 days"
    npmrc = (ROOT / "mcp-servers/node/.npmrc").read_text(encoding="utf-8")
    assert "min-release-age=7" in npmrc.splitlines()
    dependabot = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    assert all(u["cooldown"]["default-days"] >= 7 for u in dependabot["updates"])


@pytest.mark.parametrize("path", sorted((ROOT / "configs").glob("*.example.yaml")), ids=str)
def test_examples_use_the_installed_servers(path: Path) -> None:
    servers = yaml.safe_load(path.read_text(encoding="utf-8")).get("mcp", {}).get("servers", {})
    for name, server in servers.items():
        if "command" in server:
            assert server["command"] == IMAGE_COMMANDS[name]


def test_record_covers_the_level_table() -> None:
    assert set(RECORD) == set(IMAGE_COMMANDS)
    for server, tools in RECORD.items():
        assert LEVELS.table_tools(server) <= {f"{server}.{t}" for t in tools}


def test_every_wikipedia_tool_is_decided() -> None:
    """版を上げて増えた wikipedia のツールは、レベルを決めるか見送るかを明示する。"""
    listed = {n.removeprefix("wikipedia.") for n in LEVELS.table_tools("wikipedia")}
    assert set(RECORD["wikipedia"]) == listed | {f"wikipedia_{n}" for n in listed}


def test_differences_reports_every_change() -> None:
    old: Tools = {"a": {"x": ["p"], "y": []}, "gone": {}}
    new: Tools = {"a": {"x": ["p", "q"], "z": []}, "new": {}}
    assert differences(old, old) == []
    assert differences(old, new) == [
        "a.z: 増えたツール",
        "a.y: なくなったツール",
        "a.x: 引数が変わりました ['p'] -> ['p', 'q']",
        "gone: 起動できないか、設定にありません",
        "new: 記録にありません",
    ]


def test_image_user_and_group_have_the_same_fixed_id() -> None:
    """config.yaml を「グループ 10001、0640」で読ませる案内と、イメージを一致させる。"""
    dockerfile = (Path(__file__).parents[2] / "Dockerfile").read_text("utf-8")
    assert "groupadd --system --gid 10001 tsumugi" in dockerfile
    assert "--uid 10001 --gid 10001" in dockerfile
