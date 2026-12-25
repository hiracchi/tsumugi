"""check_shell は文字列を判定するだけで、コマンドは実行しない。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tsumugi.core.safety import UnsafePathError, check_path, check_shell


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat a.txt | grep x | head -n 3",
        "df && free; ps",
        "grep 'a b' file || echo none",
    ],
)
def test_allowed_shell(command: str) -> None:
    result = check_shell(command)
    assert not result.blocked, result.reason
    assert result.segments
    assert not result.has_redirect


@pytest.mark.parametrize(
    "command",
    [
        # validator.py から移植したケース
        "sudo ls",
        "ls && shutdown -h now",
        "ls | reboot",
        "ls; systemctl stop x",
        "rm -rf tmp",
        "rm -f a",
        "rm --recursive a",
        "rm -v -r a",
        "mkfs.ext4 disk",
        "dd if=a of=/dev/sda",
        ":(){ :|:& };:",
        "echo `whoami`",
        "echo $(whoami)",
        # 迂回の試み
        "cat <(ls)",
        "/usr/bin/sudo ls",
        "SUDO ls",
        "'su'do ls",
        "s\\udo ls",
        "ls & reboot",
        "ls\nreboot",
        "ls || kill 1",
        "env sudo ls",
        "xargs kill",
        "bash -c 'reboot'",
        "X=1 reboot",
        "$CMD now",
        "{sudo,ls}",
        "$'\\x73udo' ls",
        "! reboot",
        "(reboot)",
        "ls 'a",
        "",
        "   ",
        ";;",
        "a" * 5000,
    ],
)
def test_blocked_shell(command: str) -> None:
    result = check_shell(command)
    assert result.blocked, command
    assert result.reason


def test_redirect_is_flagged() -> None:
    result = check_shell("echo a > out.txt")
    assert not result.blocked
    assert result.has_redirect


def test_check_path(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    base = root.resolve()
    assert check_path("a/b", root) == base / "a" / "b"
    assert check_path(".", root) == base
    assert check_path(str(base / "a"), root) == base / "a"
    (root / "file").write_text("x")
    for bad in ("..", "a/../../b", str(tmp_path / "x"), "file/x", "~root", "a\u202eb", None, 3):
        with pytest.raises(UnsafePathError):
            check_path(bad, root)


def test_check_path_symlinked_root_is_resolved(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert check_path("a", tmp_path / "alias") == (tmp_path / "real").resolve() / "a"
