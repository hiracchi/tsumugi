"""bot に返す文章の、手元のパスの置き換え。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tsumugi.backends.scrub import Scrubber

HOME = Path("/srv/people/someone")
WS = HOME / "work" / "ws"


@pytest.fixture
def scrub() -> Scrubber:
    return Scrubber({"proj": WS}, HOME)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{WS}", "proj"),
        (f"{WS}/src/a.py:3", "proj/src/a.py:3"),
        (f"file://{WS}/a", "file://proj/a"),
        (f"パスは{WS}です", "パスはprojです"),
        (f"ここは {WS}. 次の文", "ここは proj. 次の文"),
        (f"({WS})", "(proj)"),
        # 似た名前の別のフォルダは、作業場所にしない(利用者名は、ホームの置換で隠れる)
        (f"{WS}-old/a", "~/work/ws-old/a"),
        (f"{WS}2", "~/work/ws2"),
        (f"{WS}_b", "~/work/ws_b"),
        (f"{WS}.bak", "~/work/ws.bak"),
        (f"/mnt{WS}", "/mnt~/work/ws"),
        (f"{HOME}/.config", "~/.config"),
        (f"{HOME}を見て", "~を見て"),
        (f"場所は {HOME}.", "場所は ~."),
        (f"{HOME}x/a", f"{HOME}x/a"),
        (f"{HOME}-old", f"{HOME}-old"),
        (f"{HOME}_2", f"{HOME}_2"),
        (f"{HOME}.bak", f"{HOME}.bak"),
        (".claude/projects/-srv-people-someone-work-ws/a", ".claude/projects/~-work-ws/a"),
        ("-srv-people-someonex", "-srv-people-someonex"),
    ],
)
def test_paths(scrub: Scrubber, text: str, expected: str) -> None:
    assert scrub(text) == expected


def test_longer_workspace_is_replaced_first() -> None:
    scrub = Scrubber({"outer": WS, "inner": WS / "sub"}, HOME)
    assert scrub(f"{WS}/sub/a {WS}/b") == "inner/a outer/b"


def test_configured_and_resolved_paths(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "ws").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    scrub = Scrubber({"proj": link / "ws"}, link)
    assert scrub(f"{link}/ws/a {real}/ws/b {link}/c {real}/d") == "proj/a proj/b ~/c ~/d"


def test_root_home_is_not_replaced() -> None:
    assert Scrubber({}, Path("/"))("/usr/bin a-b") == "/usr/bin a-b"
