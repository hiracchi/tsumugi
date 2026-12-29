from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tsumugi.config import ConfigError, TsumugiConfig, load_config
from tsumugi.config.loader import collect_warnings

ENV = {"T_TOKEN": "x" * 20, "T_HMAC": "h" * 32}
ENV_WITH_HUB = {**ENV, "T_HUB_TOKEN": "b" * 24}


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


def valid_hub() -> dict[str, Any]:
    return {
        "enabled": True,
        "bridge": {
            "socket": "/run/tsumugi-hub/bridge.sock",
            "token_env": "T_HUB_TOKEN",
        },
        "workspaces": ["tsumugi"],
        "device_api": {"enabled": False},
    }


def write(tmp_path: Path, data: dict[str, Any], mode: int = 0o600) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    p.chmod(mode)
    return p


def validate_errors(data: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as ei:
        TsumugiConfig.model_validate(data)
    return str(ei.value)


def test_without_hub_section(tmp_path: Path) -> None:
    cfg = TsumugiConfig.model_validate(minimal())
    assert cfg.hub is None
    assert cfg.env_refs() == ["T_TOKEN", "T_HMAC"]
    loaded = load_config(write(tmp_path, minimal()), ENV)
    assert loaded.config.hub is None
    assert not any("Hub" in w for w in loaded.warnings)


def test_disabled_hub_section(tmp_path: Path) -> None:
    data = minimal()
    data["hub"] = {}
    cfg = TsumugiConfig.model_validate(data)
    assert cfg.hub is not None
    assert cfg.hub.enabled is False
    assert cfg.hub.bridge is None
    assert cfg.hub.workspaces == []
    assert cfg.hub.device_api.enabled is False
    assert cfg.env_refs() == ["T_TOKEN", "T_HMAC"]

    # 無効な節では bridge を書いてあっても token_env を要求しない
    data_with_bridge = minimal()
    data_with_bridge["hub"] = {
        "enabled": False,
        "bridge": {
            "socket": "/run/tsumugi-hub/bridge.sock",
            "token_env": "T_HUB_TOKEN",
        },
        "workspaces": ["tsumugi"],
    }
    cfg2 = TsumugiConfig.model_validate(data_with_bridge)
    assert cfg2.env_refs() == ["T_TOKEN", "T_HMAC"]
    loaded = load_config(write(tmp_path, data_with_bridge), ENV)
    assert loaded.config.hub is not None
    assert loaded.config.hub.enabled is False
    assert not any("Hub" in w for w in loaded.warnings)


def test_enabled_hub_section() -> None:
    data = minimal()
    data["hub"] = valid_hub()
    data["hub"]["workspaces"] = ["tsumugi", "repo_2-a"]
    cfg = TsumugiConfig.model_validate(data)
    assert cfg.hub is not None
    assert cfg.hub.enabled is True
    assert cfg.hub.bridge is not None
    assert cfg.hub.bridge.socket == Path("/run/tsumugi-hub/bridge.sock")
    assert cfg.hub.bridge.token_env == "T_HUB_TOKEN"
    assert cfg.hub.workspaces == ["tsumugi", "repo_2-a"]
    assert cfg.hub.device_api.enabled is False
    assert cfg.env_refs() == ["T_TOKEN", "T_HMAC", "T_HUB_TOKEN"]


@pytest.mark.parametrize("profile", ["lab", "research"])
@pytest.mark.parametrize(
    "hub_value",
    [
        {
            "enabled": True,
            "bridge": {"socket": "/run/b.sock", "token_env": "T_B"},
            "workspaces": ["w"],
        },
        {"enabled": False},
        {},
        None,
    ],
    ids=["enabled_true", "enabled_false", "empty_dict", "null"],
)
def test_non_personal_profiles_reject_hub_section(
    tmp_path: Path,
    profile: str,
    hub_value: dict[str, Any] | None,
) -> None:
    data = minimal(profile)
    data["hub"] = hub_value
    err = validate_errors(data)
    assert profile in err
    assert "hub" in err

    path = write(tmp_path, data)
    with pytest.raises(ConfigError, match="hub"):
        load_config(path, ENV_WITH_HUB)


@pytest.mark.parametrize("profile", ["lab", "research"])
def test_non_personal_profiles_reject_bare_yaml_hub_key(tmp_path: Path, profile: str) -> None:
    path = write(tmp_path, minimal(profile))
    # YAML で `hub:` とだけ書いた場合(値は null)も拒否する
    path.write_text(path.read_text(encoding="utf-8") + "hub:\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="hub"):
        load_config(path, ENV)


def test_enabled_requires_bridge() -> None:
    data = minimal()
    hub = valid_hub()
    del hub["bridge"]
    data["hub"] = hub
    assert "bridge" in validate_errors(data)

    data2 = minimal()
    data2["hub"] = {**valid_hub(), "bridge": None}
    assert "bridge" in validate_errors(data2)


def test_enabled_requires_non_empty_workspaces() -> None:
    data = minimal()
    data["hub"] = {**valid_hub(), "workspaces": []}
    assert "workspaces" in validate_errors(data)


@pytest.mark.parametrize("enabled", [True, False])
def test_duplicate_workspaces_rejected(enabled: bool) -> None:
    data = minimal()
    data["hub"] = {**valid_hub(), "enabled": enabled, "workspaces": ["ws", "ws"]}
    assert "重複" in validate_errors(data)


@pytest.mark.parametrize(
    "bad_ws",
    [
        "",
        ".",
        "..",
        "../ws",
        "a/b",
        r"a\b",
        "/etc/tsumugi",
        "-bad",
        "_bad",
        "bad space",
        "bad.dot",
        "a" * 33,
    ],
)
def test_invalid_workspace_key_rejected(bad_ws: str) -> None:
    data = minimal()
    data["hub"] = {**valid_hub(), "workspaces": [bad_ws]}
    assert "workspaces" in validate_errors(data)


@pytest.mark.parametrize(
    "bad_socket", ["bridge.sock", "./bridge.sock", "../run/bridge.sock", "run/b.sock"]
)
def test_relative_bridge_socket_rejected(bad_socket: str) -> None:
    data = minimal()
    hub = valid_hub()
    hub["bridge"]["socket"] = bad_socket
    data["hub"] = hub
    assert "絶対パス" in validate_errors(data)


@pytest.mark.parametrize("bad_env", ["", "1BAD", "BAD-ENV", "BAD ENV"])
def test_invalid_bridge_token_env_rejected(bad_env: str) -> None:
    data = minimal()
    hub = valid_hub()
    hub["bridge"]["token_env"] = bad_env
    data["hub"] = hub
    assert "token_env" in validate_errors(data)


def test_unknown_keys_rejected() -> None:
    data = minimal()
    data["hub"] = {**valid_hub(), "extra_key": 1}
    assert "extra_key" in validate_errors(data)

    data2 = minimal()
    hub2 = valid_hub()
    hub2["bridge"]["extra_bridge"] = 1
    data2["hub"] = hub2
    assert "extra_bridge" in validate_errors(data2)

    data3 = minimal()
    hub3 = valid_hub()
    hub3["device_api"]["extra_device"] = 1
    data3["hub"] = hub3
    assert "extra_device" in validate_errors(data3)


@pytest.mark.parametrize("hub_enabled", [True, False])
def test_device_api_enabled_true_rejected(hub_enabled: bool) -> None:
    data = minimal()
    data["hub"] = {
        **valid_hub(),
        "enabled": hub_enabled,
        "device_api": {"enabled": True},
    }
    err = validate_errors(data)
    assert "device_api" in err
    assert "まだ実装していません" in err


def test_missing_bridge_token_env_fails_only_when_enabled(tmp_path: Path) -> None:
    data = minimal()
    data["hub"] = valid_hub()
    enabled_path = write(tmp_path, data)
    with pytest.raises(ConfigError) as ei:
        load_config(enabled_path, ENV)
    assert ei.value.problems == ["環境変数 T_HUB_TOKEN が未設定です"]

    loaded = load_config(enabled_path, ENV_WITH_HUB)
    assert loaded.env["T_HUB_TOKEN"] == ENV_WITH_HUB["T_HUB_TOKEN"]

    data["hub"]["enabled"] = False
    disabled_path = write(tmp_path, data)
    loaded_disabled = load_config(disabled_path, ENV)
    assert "T_HUB_TOKEN" not in loaded_disabled.env


def test_warning_when_hub_enabled(tmp_path: Path) -> None:
    data = minimal()
    data["hub"] = valid_hub()
    cfg = TsumugiConfig.model_validate(data)
    warns = collect_warnings(cfg)
    hub_warns = [w for w in warns if "Hub" in w]
    assert len(hub_warns) == 1
    assert "まだ実装されていない" in hub_warns[0]
    assert "開始できません" in hub_warns[0]

    loaded = load_config(write(tmp_path, data), ENV_WITH_HUB)
    assert sum("Hub" in w for w in loaded.warnings) == 1

    # 無効時や節なしのときは警告を出さない
    data["hub"]["enabled"] = False
    assert not any("Hub" in w for w in collect_warnings(TsumugiConfig.model_validate(data)))
    assert not any("Hub" in w for w in collect_warnings(TsumugiConfig.model_validate(minimal())))


def test_max_sessions_default_and_bounds() -> None:
    data = minimal()
    data["hub"] = valid_hub()
    cfg = TsumugiConfig.model_validate(data)
    assert cfg.hub is not None
    assert cfg.hub.max_sessions == 2

    for valid_n in (1, 8):
        d = minimal()
        d["hub"] = {**valid_hub(), "max_sessions": valid_n}
        parsed = TsumugiConfig.model_validate(d)
        assert parsed.hub is not None
        assert parsed.hub.max_sessions == valid_n

    for invalid_n in (0, -1, 9):
        d = minimal()
        d["hub"] = {**valid_hub(), "max_sessions": invalid_n}
        assert "max_sessions" in validate_errors(d)
