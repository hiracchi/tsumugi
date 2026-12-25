from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.conftest import make_config
from tsumugi.config import ConfigError, TsumugiConfig
from tsumugi.core.policy import check_mcp_config, load_tool_levels

FILESYSTEM: dict[str, Any] = {
    "scope": "per_user",
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem", "${user_workspace}"],
}
MEMORY: dict[str, Any] = {
    "scope": "per_user",
    "command": "npx",
    "env": {"MEMORY_FILE_PATH": "${user_memory_file}"},
}


def with_servers(tmp_path: Path, servers: dict[str, Any]) -> TsumugiConfig:
    data = make_config(tmp_path).model_dump()
    data["mcp"] = {"servers": servers}
    return TsumugiConfig.model_validate(data)


@pytest.mark.parametrize("name", ["personal", "research", "lab"])
def test_examples_pass(name: str) -> None:
    path = Path(__file__).parents[2] / "configs" / f"{name}.example.yaml"
    config = TsumugiConfig.model_validate(yaml.safe_load(path.read_text()))
    check_mcp_config(config, load_tool_levels())


@pytest.mark.parametrize(
    "servers",
    [
        {"unknown": {"command": "x"}},
        {"ssh": {"command": "x"}},
        {"filesystem": {**FILESYSTEM, "scope": "shared"}},
        {"filesystem": {**FILESYSTEM, "args": [*FILESYSTEM["args"], "/data"]}},
        {"filesystem": {**FILESYSTEM, "args": ["server"]}},
        {"memory": {**MEMORY, "scope": "shared"}},
        {"memory": {**MEMORY, "env": {}}},
        {"wikipedia": {"command": "x", "args": ["${user_workspace}"]}},
        {"code-interpreter": {"scope": "per_user", "command": "python"}},
    ],
)
def test_unsafe_mcp_config_is_refused(tmp_path: Path, servers: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        check_mcp_config(with_servers(tmp_path, servers), load_tool_levels())


def test_safe_mcp_config(tmp_path: Path) -> None:
    config = with_servers(tmp_path, {"filesystem": FILESYSTEM, "memory": MEMORY})
    check_mcp_config(config, load_tool_levels())


def test_unreadable_policy_refuses_startup(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="policy"):
        load_tool_levels(tmp_path)
