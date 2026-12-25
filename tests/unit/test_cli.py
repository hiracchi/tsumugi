from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.fakes.adapter import FakeAdapter
from tsumugi import cli
from tsumugi.cli import main
from tsumugi.core.store import Store


def make_config(tmp_path: Path) -> Path:
    data: dict[str, Any] = {
        "version": 1,
        "instance": {"name": "t", "profile": "personal", "data_dir": str(tmp_path / "data")},
        "adapters": [{"type": "discord", "token_env": "T_TOKEN"}],
        "auth": {"admins": [{"id": "discord:0000000000000000003", "name": "me"}]},
        "llm": {
            "default_preset": "fast",
            "presets": {"fast": {"provider": "p", "model": "m"}},
            "providers": {"p": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"}},
        },
        "audit": {"hmac_key_env": "T_HMAC"},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T_TOKEN", "x" * 20)
    monkeypatch.setenv("T_HMAC", "h" * 32)


def test_check_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check-config", "--config", str(make_config(tmp_path))]) == 0
    assert "有効" in capsys.readouterr().out


def test_check_config_fails_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("T_HMAC")
    assert main(["check-config", "--config", str(make_config(tmp_path))]) == 1
    assert "T_HMAC" in capsys.readouterr().err


def test_migrate_then_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(make_config(tmp_path))
    assert main(["migrate", "--config", cfg]) == 0
    assert "[1, 2, 3]" in capsys.readouterr().out
    assert main(["migrate", "--config", cfg]) == 0
    assert "なし" in capsys.readouterr().out
    assert main(["audit", "verify", "--config", cfg]) == 0
    assert "OK" in capsys.readouterr().out


def test_verify_fails_on_tamper(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = make_config(tmp_path)
    assert main(["migrate", "--config", str(cfg)]) == 0

    async def insert_bogus_row() -> None:
        db = tmp_path / "data" / "tsumugi.db"
        async with await Store.open(db) as store, store.transaction() as conn:
            await conn.execute(
                "INSERT INTO audit_events (ts, event, detail_json, prev_hash, hash)"
                " VALUES ('2026-01-01T00:00:00+00:00', 'tool_call', '{}', ?, ?)",
                ("0" * 64, "e" * 64),
            )

    asyncio.run(insert_bogus_row())
    capsys.readouterr()
    assert main(["audit", "verify", "--config", str(cfg)]) == 1
    assert "失敗" in capsys.readouterr().err


def test_run_is_not_implemented_in_m0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--config", str(make_config(tmp_path))]) == 2
    assert "未実装" in capsys.readouterr().err


def test_data_dir_lock_blocks_second_process(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tsumugi.config.loader import DataDirLock

    cfg = str(make_config(tmp_path))
    with DataDirLock(tmp_path / "data"):
        assert main(["migrate", "--config", cfg]) == 1
    assert "別のプロセス" in capsys.readouterr().err


def test_run_serves_with_adapters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[int] = []

    async def fake_run_app(instance: Any) -> int:
        await instance.stop()
        served.append(1)
        return 0

    monkeypatch.setattr(cli, "create_adapters", lambda loaded: [FakeAdapter()])
    monkeypatch.setattr(cli, "run_app", fake_run_app)
    monkeypatch.setattr(cli, "protect_process_memory", lambda: served.append(0))
    assert main(["run", "--config", str(make_config(tmp_path))]) == 0
    assert served == [0, 1]


def test_protect_process_memory_blocks_proc_access() -> None:
    code = (
        "import ctypes\n"
        "from tsumugi import app as m\n"
        "m.protect_process_memory()\n"
        "print(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))\n"  # PR_GET_DUMPABLE
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, check=True, text=True)
    assert out.stdout.strip() == "0"
