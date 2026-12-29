from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.fakes.adapter import FakeAdapter
from tsumugi import cli
from tsumugi.adapters.base import AdapterStartError
from tsumugi.adapters.discord.adapter import DiscordAdapter
from tsumugi.cli import main
from tsumugi.config.loader import ConfigError, load_config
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


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    tsumugi = logging.getLogger("tsumugi")
    httpx = logging.getLogger("httpx")
    genai = logging.getLogger("google.genai")
    handlers = root.handlers[:]
    root_level, tsumugi_level = root.level, tsumugi.level
    httpx_level, genai_level = httpx.level, genai.level
    for handler in handlers:
        root.removeHandler(handler)
    try:
        yield
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(root_level)
        tsumugi.setLevel(tsumugi_level)
        httpx.setLevel(httpx_level)
        genai.setLevel(genai_level)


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
    assert "[1, 2, 3, 4, 5, 6]" in capsys.readouterr().out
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


def test_data_dir_lock_blocks_second_process(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tsumugi.config.loader import DataDirLock

    cfg = str(make_config(tmp_path))
    with DataDirLock(tmp_path / "data"):
        assert main(["migrate", "--config", cfg]) == 1
    assert "別のプロセス" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["check-config", "run"])
def test_short_hmac_key_is_a_clear_error(
    tmp_path: Path,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restore_logging: None,
) -> None:
    monkeypatch.setenv("T_HMAC", "tiny-secret")
    monkeypatch.setattr(cli, "create_adapters", lambda loaded: [FakeAdapter()])
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    assert main([command, "--config", str(make_config(tmp_path))]) == 1
    output = capsys.readouterr()
    assert "T_HMAC" in output.err
    assert "16 バイト" in output.err
    assert "tiny-secret" not in output.out + output.err


def test_verify_works_while_data_dir_is_in_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tsumugi.config.loader import DataDirLock

    cfg = str(make_config(tmp_path))
    assert main(["migrate", "--config", cfg]) == 0
    with DataDirLock(tmp_path / "data"):
        assert main(["audit", "verify", "--config", cfg]) == 0
    assert "OK" in capsys.readouterr().out


def test_verify_does_not_create_a_missing_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["audit", "verify", "--config", str(make_config(tmp_path))]) == 1
    assert "DB がありません" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_verify_reports_an_unreadable_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "tsumugi.db").write_bytes(b"not a database" * 100)
    assert main(["audit", "verify", "--config", str(make_config(tmp_path))]) == 1
    assert "監査ログの検証: 失敗" in capsys.readouterr().err


def test_run_serves_with_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_logging: None
) -> None:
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


def test_run_configures_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restore_logging: None,
) -> None:
    logging.getLogger("httpx").setLevel("INFO")
    logging.getLogger("google.genai").setLevel("INFO")

    async def serve(*args: Any, **kwargs: Any) -> int:
        logging.getLogger("tsumugi.test").info("接続確認")
        logging.getLogger("httpx").info("secret URL")
        logging.getLogger("google.genai").info("secret URL")
        logging.getLogger("httpx").warning("警告")
        return 0

    monkeypatch.setattr(cli, "_serve", serve)
    monkeypatch.setattr(cli, "create_adapters", lambda loaded: [FakeAdapter()])
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    assert main(["run", "--config", str(make_config(tmp_path))]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert re.search(r"\d{4}-\d\d-\d\d .* INFO tsumugi\.test 接続確認", captured.err)
    assert "WARNING httpx 警告" in captured.err
    assert "secret URL" not in captured.err


def test_check_config_does_not_configure_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("run 以外ではログを設定しない")

    level = logging.getLogger("tsumugi").level
    monkeypatch.setattr(logging, "basicConfig", fail)
    assert main(["check-config", "--config", str(make_config(tmp_path))]) == 0
    assert logging.getLogger("tsumugi").level == level


def test_create_discord_adapter(tmp_path: Path) -> None:
    path = make_config(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["instance"]["command_name"] = "test"
    data["adapters"][0]["allow_dm"] = True
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    loaded = load_config(path)
    adapters = cli.create_adapters(loaded)
    assert len(adapters) == 1
    assert isinstance(adapters[0], DiscordAdapter)
    assert adapters[0]._token == "x" * 20
    assert adapters[0].tree.get_command("test") is not None


@pytest.mark.parametrize("field", ["allowed_guilds", "allowed_channels"])
def test_check_config_rejects_non_numeric_ids(
    tmp_path: Path, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_config(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"][0][field] = ["secret-id"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match=field) as error:
        load_config(path)
    assert "secret-id" not in str(error.value)
    assert main(["check-config", "--config", str(path)]) == 1
    output = capsys.readouterr().err
    assert field in output
    assert "secret-id" not in output


async def test_serve_connects_fatal_to_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = load_config(make_config(tmp_path))
    adapter = DiscordAdapter(loaded.config.adapters[0], "dummy", "tg")
    fake = FakeAdapter()

    class FakeApp:
        def __init__(self) -> None:
            self.restart_requested = False

        @classmethod
        async def build(cls, *args: Any, **kwargs: Any) -> FakeApp:
            return cls()

        def request_restart(self) -> None:
            self.restart_requested = True

    async def run(instance: FakeApp) -> int:
        assert adapter.on_fatal is not None
        assert fake.on_fatal == adapter.on_fatal
        adapter.on_fatal()
        assert instance.restart_requested
        return 3

    monkeypatch.setattr(cli, "App", FakeApp)
    monkeypatch.setattr(cli, "run_app", run)
    assert await cli._serve(loaded, [adapter, fake]) == 3


def test_run_reports_adapter_start_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restore_logging: None,
) -> None:
    async def fail(*args: Any, **kwargs: Any) -> int:
        raise AdapterStartError("Discord の起動に失敗しました")

    monkeypatch.setattr(cli, "_serve", fail)
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    assert main(["run", "--config", str(make_config(tmp_path))]) == 1
    assert "エラー: Discord の起動に失敗しました" in capsys.readouterr().err


def test_protect_process_memory_blocks_proc_access() -> None:
    code = (
        "import ctypes\n"
        "from tsumugi import app as m\n"
        "m.protect_process_memory()\n"
        "print(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))\n"  # PR_GET_DUMPABLE
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, check=True, text=True)
    assert out.stdout.strip() == "0"
