from __future__ import annotations

import copy
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from tsumugi.config import ConfigError, TsumugiConfig, load_config
from tsumugi.config.loader import DataDirLock

CONFIGS = Path(__file__).resolve().parents[2] / "configs"
# hub-bridge の設定は別の形式(test_bridge.py で確かめる)
EXAMPLES = sorted(p for p in CONFIGS.glob("*.example.yaml") if p.name != "hub-bridge.example.yaml")


def env_for(cfg: TsumugiConfig) -> dict[str, str]:
    return {n: "dummy-value-for-test-0123456789" for n in cfg.env_refs()}


def minimal(profile: str = "personal") -> dict[str, Any]:
    return {
        "version": 1,
        "instance": {"name": "t", "profile": profile, "data_dir": "/data"},
        "adapters": [{"type": "discord", "token_env": "T_TOKEN"}],
        "auth": {"admins": [{"id": "discord:0000000000000000003", "name": "me"}]},
        "llm": {
            "default_preset": "fast",
            "presets": {"fast": {"provider": "p", "model": "m"}},
            "providers": {"p": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"}},
        },
        "audit": {"hmac_key_env": "T_HMAC"},
    }


def write(tmp_path: Path, data: dict[str, Any], mode: int = 0o600) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    p.chmod(mode)
    return p


ENV = {"T_TOKEN": "x" * 20, "T_HMAC": "h" * 32}


def validate_errors(data: dict[str, Any]) -> str:
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as ei:
        TsumugiConfig.model_validate(data)
    return str(ei.value)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_configs_are_valid(path: Path) -> None:
    cfg = TsumugiConfig.model_validate(yaml.safe_load(path.read_text("utf-8")))
    loaded = load_config(path, env_for(cfg))
    assert loaded.config.instance.profile in path.name
    # 例の設定に、リポジトリ内で git の警告が出るのは想定内。環境変数の警告は出ない
    assert all("環境変数" not in w for w in loaded.warnings)


def test_there_are_three_examples() -> None:
    assert {p.name for p in EXAMPLES} == {
        "lab.example.yaml",
        "personal.example.yaml",
        "research.example.yaml",
    }


def test_profile_defaults_applied(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, minimal("lab")), ENV).config
    assert cfg.approval.allow_self_approval is False
    assert cfg.history.isolation == "user_thread"
    assert cfg.llm.cloud_requires_admin_approval is True
    assert cfg.llm.allow_cloud_fallback is False
    assert cfg.bodylog.notify_members is True
    p = load_config(write(tmp_path, minimal("personal")), ENV).config
    assert p.approval.allow_self_approval is True
    assert p.history.isolation == "user"
    assert p.llm.allow_cloud_fallback is True


def test_explicit_value_overrides_profile_default() -> None:
    data = minimal("personal")
    data["history"] = {"isolation": "user_thread"}
    assert TsumugiConfig.model_validate(data).history.isolation == "user_thread"


def test_defaults() -> None:
    cfg = TsumugiConfig.model_validate(minimal())
    assert cfg.instance.command_name == "tg"
    assert cfg.queue.max_concurrent == 1
    assert cfg.approval.timeout_sec == 300
    assert cfg.approval.max_awaiting == 5
    assert cfg.audit.retain_days == 365
    assert cfg.bodylog.retain_days == 90


def test_lab_rejects_cloud_fallback_and_self_approval() -> None:
    data = minimal("lab")
    data["llm"]["allow_cloud_fallback"] = True
    assert "allow_cloud_fallback" in validate_errors(data)
    data = minimal("lab")
    data["approval"] = {"allow_self_approval": True}
    assert "allow_self_approval" in validate_errors(data)


def test_no_admins_rejected() -> None:
    data = minimal()
    data["auth"] = {"admins": [], "members": [{"id": "discord:1", "name": "bob"}]}
    assert "admins" in validate_errors(data)
    data["auth"] = {}
    assert "admins" in validate_errors(data)


def test_no_adapters_rejected() -> None:
    data = minimal()
    data["adapters"] = []
    assert "adapters" in validate_errors(data)


def test_duplicate_adapter_type_rejected() -> None:
    data = minimal()
    data["adapters"].append({"type": "discord", "token_env": "OTHER_TOKEN"})
    assert "重複" in validate_errors(data)


def test_duplicate_principal_rejected() -> None:
    data = minimal()
    data["auth"]["members"] = [{"id": "discord:0000000000000000003", "name": "dup"}]
    assert "重複" in validate_errors(data)


@pytest.mark.parametrize("bad", ["123", "Discord:1", "discord:", "discord:a b"])
def test_principal_id_format(bad: str) -> None:
    data = minimal()
    data["auth"]["admins"][0]["id"] = bad
    assert "主体 ID" in validate_errors(data)


def test_unknown_key_rejected() -> None:
    data = minimal()
    data["instnce"] = {}
    assert "instnce" in validate_errors(data)
    data = minimal()
    data["audit"]["log_prompts"] = False  # 廃止済みの項目
    assert "log_prompts" in validate_errors(data)


def test_dangling_preset_and_provider() -> None:
    data = minimal()
    data["llm"]["default_preset"] = "nope"
    assert "default_preset" in validate_errors(data)
    data = minimal()
    data["llm"]["presets"]["fast"]["provider"] = "nope"
    assert "provider" in validate_errors(data)


def test_provider_requirements() -> None:
    data = minimal()
    data["llm"]["providers"]["p"] = {"kind": "gemini"}
    assert "api_key_env" in validate_errors(data)
    data["llm"]["providers"]["p"] = {"kind": "openai_compat"}
    assert "base_url" in validate_errors(data)


def test_mcp_server_requires_command_xor_runner() -> None:
    data = minimal()
    data["mcp"] = {"servers": {"a": {}}}
    assert "command" in validate_errors(data)
    data["mcp"] = {"servers": {"a": {"command": "x", "runner": "sandbox"}}}
    assert "command" in validate_errors(data)


Mutator = Callable[[dict[str, Any]], object]

INVALID_MUTATIONS: list[Mutator] = [
    lambda d: d["instance"].update(name="bad name"),
    lambda d: d["instance"].update(command_name="Bad"),
    lambda d: d["adapters"][0].update(token_env="1BAD"),
    lambda d: d.update(version=2),
    lambda d: d.update(adapters=[]),
    lambda d: d.update(queue={"max_concurrent": 0}),
    lambda d: d.update(attachments={"extra_extensions": ["log"]}),
]


@pytest.mark.parametrize("mutate", INVALID_MUTATIONS)
def test_invalid_values(mutate: Mutator) -> None:
    data = copy.deepcopy(minimal())
    mutate(data)
    validate_errors(data)  # ValidationError になること


def test_missing_env_vars_are_reported(tmp_path: Path) -> None:
    path = write(tmp_path, minimal())
    with pytest.raises(ConfigError) as ei:
        load_config(path, {"T_TOKEN": "x"})
    assert ei.value.problems == ["環境変数 T_HMAC が未設定です"]
    with pytest.raises(ConfigError) as ei:
        load_config(path, {"T_TOKEN": "", "T_HMAC": ""})  # 空は未設定と同じ
    assert len(ei.value.problems) == 2


def test_env_refs_cover_all_secrets() -> None:
    data = minimal()
    data["llm"]["providers"]["g"] = {"kind": "gemini", "api_key_env": "T_GEMINI"}
    assert TsumugiConfig.model_validate(data).env_refs() == ["T_TOKEN", "T_GEMINI", "T_HMAC"]


def test_env_values_not_in_repr(tmp_path: Path) -> None:
    loaded = load_config(write(tmp_path, minimal()), ENV)
    assert loaded.env["T_TOKEN"] == ENV["T_TOKEN"]
    assert ENV["T_TOKEN"] not in repr(loaded)


def test_load_uses_os_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    assert load_config(write(tmp_path, minimal())).env["T_HMAC"] == ENV["T_HMAC"]


def test_bad_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="読めません"):
        load_config(tmp_path / "missing.yaml", ENV)
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [1, 2", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        load_config(bad, ENV)
    bad.write_text("- 1\n- 2\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="マッピング"):
        load_config(bad, ENV)
    bad.write_text("version: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad, ENV)


def test_warning_single_admin_without_self_approval(tmp_path: Path) -> None:
    data = minimal("lab")
    loaded = load_config(write(tmp_path, data), ENV)
    assert any("admin が 1 人だけ" in w for w in loaded.warnings)
    data["auth"]["admins"].append({"id": "discord:0000000000000000005", "name": "carol"})
    loaded = load_config(write(tmp_path, data), ENV)
    assert not any("admin が 1 人だけ" in w for w in loaded.warnings)


def test_warning_downloading_mcp(tmp_path: Path) -> None:
    data = minimal()
    data["mcp"] = {
        "servers": {
            "unpinned_uvx": {"command": "uvx", "args": ["mcp-server-fetch"]},
            "pinned_uvx": {"command": "uvx", "args": ["mcp-server-fetch==1.2.3"]},
            "unpinned_npx": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-memory"],
            },
            "pinned_npx": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-memory@1.2.3"],
            },
            "other": {"command": "python", "args": ["-m", "x"]},
            "sandbox": {"runner": "sandbox"},
        }
    }
    warns = [w for w in load_config(write(tmp_path, data), ENV).warnings if "固定" in w]
    # 直接の版を指定しても依存は固定されないので、npx と uvx はすべて警告する
    assert sorted(w.split("'")[1] for w in warns) == [
        "pinned_npx",
        "pinned_uvx",
        "unpinned_npx",
        "unpinned_uvx",
    ]


def test_warning_permissions(tmp_path: Path) -> None:
    ok = load_config(write(tmp_path, minimal(), 0o640), ENV)
    assert not any("パーミッション" in w for w in ok.warnings)
    wide = load_config(write(tmp_path, minimal(), 0o644), ENV)
    assert any("パーミッション" in w for w in wide.warnings)


def test_warning_env_file_permissions(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\n", encoding="utf-8")
    env_file.chmod(0o666)
    loaded = load_config(write(tmp_path, minimal()), ENV, env_file=env_file)
    assert any(".env" in w and "パーミッション" in w for w in loaded.warnings)


def test_warning_config_inside_git_worktree(tmp_path: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = write(tmp_path, minimal())
    warns = load_config(path, ENV).warnings
    assert any("作業ツリーの中" in w for w in warns)
    assert not any("追跡" in w for w in warns)
    subprocess.run(["git", "-C", str(tmp_path), "add", "config.yaml"], check=True)
    assert any("追跡" in w for w in load_config(path, ENV).warnings)


def test_data_dir_lock(tmp_path: Path) -> None:
    with DataDirLock(tmp_path / "d"), pytest.raises(ConfigError, match="別のプロセス"):
        DataDirLock(tmp_path / "d").acquire()
    # 解放後は取り直せる
    with DataDirLock(tmp_path / "d"):
        pass
    assert os.path.exists(tmp_path / "d" / DataDirLock.LOCK_NAME)


def _example(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((CONFIGS / name).read_text("utf-8"))
    return data


def test_personal_example_has_the_implemented_mcp_servers() -> None:
    servers = _example("personal.example.yaml")["mcp"]["servers"]
    assert set(servers) == {"wikipedia", "duckduckgo", "fetch", "filesystem", "memory"}


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_examples_use_the_confirmed_gemini_model(path: Path) -> None:
    llm = _example(path.name)["llm"]
    models = {
        p["model"]
        for p in llm["presets"].values()
        if llm["providers"][p["provider"]]["kind"] == "gemini"
    }
    assert models == {"gemini-3.8-flash"}


def test_short_hmac_key_is_rejected_without_showing_it(tmp_path: Path) -> None:
    path = write(tmp_path, minimal())
    with pytest.raises(ConfigError, match="T_HMAC") as error:
        load_config(path, {**ENV, "T_HMAC": "short-secret-15"})
    assert "16" in str(error.value)
    assert "short-secret-15" not in str(error.value)
    load_config(path, {**ENV, "T_HMAC": "k" * 16})
    # 文字数ではなくバイト数で数える(日本語は 1 文字 3 バイト)
    load_config(path, {**ENV, "T_HMAC": "鍵" * 6})
