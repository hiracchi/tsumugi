from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tsumugi.core.isolation import IsolationError, UserPaths, history_key, safe_principal_name
from tsumugi.core.types import InboundMessage

A = "discord:0000000000000000003"
B = "discord:0000000000000000004"


def test_safe_names_do_not_collide() -> None:
    assert safe_principal_name(A) == "discord_0000000000000000003"
    assert safe_principal_name("discord:..") == "discord_.."
    assert safe_principal_name("a-b:c") != safe_principal_name("a:b_c")


@pytest.mark.parametrize(
    "principal",
    ["", "discord", "a_b:c", "discord:a/b", "discord:a\n", "discord:../x", "D:1", "d:" + "a" * 65],
)
def test_invalid_principal(tmp_path: Path, principal: str) -> None:
    with pytest.raises(IsolationError):
        UserPaths(tmp_path).workspace(principal)


def test_paths_are_separated(tmp_path: Path) -> None:
    paths = UserPaths(tmp_path)
    assert paths.workspace(A) != paths.workspace(B)
    assert paths.memory_file(A) != paths.memory_file(B)
    assert paths.attachments_dir(A) != paths.attachments_dir(B)
    assert paths.workspace(A).stat().st_mode & 0o077 == 0
    assert paths.expand("${user_workspace}", A) == str(paths.workspace(A))
    assert paths.expand("--f=${user_memory_file}", B) == f"--f={paths.memory_file(B)}"
    with pytest.raises(IsolationError):
        paths.expand("${HOME}", A)


def test_symlinked_directories_are_refused(tmp_path: Path) -> None:
    paths = UserPaths(tmp_path)
    paths.workspace(A)
    (tmp_path / "workspace" / safe_principal_name(B)).symlink_to(paths.workspace(A))
    with pytest.raises(IsolationError):
        paths.workspace(B)
    memory_dir = paths.memory_file(A).parent
    (memory_dir / f"{safe_principal_name(B)}.json").symlink_to(paths.memory_file(A))
    with pytest.raises(IsolationError):
        paths.memory_file(B)


def test_history_key() -> None:
    msg = InboundMessage("discord", A, "c1", None, "m", "t")
    thread = replace(msg, thread_id="th")
    other = replace(msg, principal=B)
    assert history_key("user", msg) == history_key("user", thread)
    assert history_key("user_thread", msg) != history_key("user_thread", thread)
    assert history_key("user_thread", msg) != history_key(
        "user_thread", replace(msg, channel_id="c2")
    )
    assert history_key("user", msg).isolation_key != history_key("user", other).isolation_key
    assert (
        history_key("user_thread", msg).isolation_key
        != history_key("user_thread", other).isolation_key
    )
