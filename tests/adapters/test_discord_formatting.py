from __future__ import annotations

from typing import Any

import pytest

from tsumugi.adapters.discord.formatting import (
    discord_length,
    mention,
    prepare_mentions,
    safe_filename,
    safe_summary,
)


def test_mentions_only_allow_marked_users() -> None:
    text, allowed = prepare_mentions(f"{mention('discord:2')} <@3> @everyone")
    assert text == "<@2> <@3> @everyone"
    actual: Any = allowed.to_dict()
    assert actual == {"users": [2], "parse": []}


def test_incomplete_mention_is_not_displayed() -> None:
    marked = mention("discord:2")
    text, allowed = prepare_mentions("前" + marked[:-1])
    assert text == "前"
    assert allowed.to_dict()["parse"] == []


@pytest.mark.parametrize("principal", ["slack:2", "discord:0", "discord:a", "discord:-2"])
def test_invalid_mention(principal: str) -> None:
    with pytest.raises(ValueError, match="主体 ID"):
        mention(principal)


def test_length_counts_emoji_safely() -> None:
    assert discord_length("あ😀") == 3


def test_filename_removes_separators_and_controls() -> None:
    assert safe_filename("../a\\b\u202etxt") == "abtxt"
    assert safe_filename("...") == "file"
    assert len(safe_filename("x" * 200)) == 100


def test_summary_cannot_break_out_of_code_block() -> None:
    text, changed = safe_summary('```\n# 日本語\n/path/a https://example.com {"a": 1}\t')
    assert changed
    assert "`" not in text
    assert text == 'ˋˋˋ\n# 日本語\n/path/a https://example.com {"a": 1}\t'


def test_summary_preserves_readable_text_and_escapes_controls() -> None:
    original = '/path https://example.com {"名": "値"}\n\t'
    assert safe_summary(original) == (original, False)
    assert safe_summary("\x00\u202e\ud800\u2028") == (
        r"\u0000\u202e\ud800\u2028",
        True,
    )
    assert safe_summary("\U000e0001") == (r"\udb40\udc01", True)
    assert safe_summary("日本語😀\u034f\U000e0100") == (
        r"日本語😀\u034f\udb40\udd00",
        True,
    )


def test_incomplete_and_unrelated_marks_preserve_following_text() -> None:
    marked = mention("discord:2")
    for partial in (marked[:6], marked[:-1], marked[:-2]):
        text, allowed = prepare_mentions(f"前{partial} 後")
        assert text == "前 後"
        assert allowed.to_dict()["parse"] == []
    assert prepare_mentions("前\u2063無関係な本文")[0] == "前無関係な本文"
    assert prepare_mentions(f"前{mention('discord:2')}後\u2063終")[0] == "前<@2>後終"
