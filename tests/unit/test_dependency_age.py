"""本体と MCP サーバーの Python の依存に、公開から 7 日待つ設定があること。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("directory", [ROOT, ROOT / "mcp-servers/python"], ids=["app", "mcp"])
def test_python_dependencies_wait_a_week(directory: Path) -> None:
    uv = tomllib.loads((directory / "pyproject.toml").read_text("utf-8"))["tool"]["uv"]
    assert uv["exclude-newer"] == "7 days"
    # 例外は日時を上限にする(false にすると、そのパッケージの待機がなくなる)
    exceptions = uv.get("exclude-newer-package", {})
    assert all(isinstance(v, str) and v.endswith("Z") for v in exceptions.values())
