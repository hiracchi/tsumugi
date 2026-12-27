"""Discord に送る文字列の整形。"""

from __future__ import annotations

import re
import secrets
import unicodedata

import discord

from tsumugi.core.approval import visible

_MARK = "\u2063"
_NONCE = secrets.token_hex(16)
_VALID_MARK = re.compile(rf"{_MARK}{_NONCE}:([0-9]{{1,20}}){_MARK}")
_PARTIAL_MARK = re.compile(
    _MARK
    + "(?:"
    + "|".join(re.escape(_NONCE[:i]) for i in range(len(_NONCE), 0, -1))
    + r")(?::[0-9]{0,20})?"
)
_PRINCIPAL = re.compile(r"discord:([0-9]{1,20})\Z", re.ASCII)


def mention(principal: str) -> str:
    """明示的に通知する主体を、送信直前まで目印付きで保持する。"""
    match = _PRINCIPAL.fullmatch(principal)
    if match is None or int(match[1]) <= 0:
        raise ValueError("Discord の主体 ID が不正です")
    return f"{_MARK}{_NONCE}:{match[1]}{_MARK}"


def prepare_mentions(text: str) -> tuple[str, discord.AllowedMentions]:
    """正しい目印だけをメンションに変え、不完全な目印を残さない。"""
    users: set[int] = set()

    def replace(match: re.Match[str]) -> str:
        user_id = int(match[1])
        users.add(user_id)
        return f"<@{user_id}>"

    text = _VALID_MARK.sub(replace, text)
    text = _PARTIAL_MARK.sub("", text).replace(_MARK, "")
    allowed = discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[discord.Object(id=user_id) for user_id in sorted(users)],
        replied_user=False,
    )
    return text, allowed


def discord_length(text: str) -> int:
    """UTF-16 のコード単位で数え、文字数を安全側に見積もる。"""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def safe_filename(filename: str, *, limit: int = 100) -> str:
    """区切り文字と制御文字を除いた短いファイル名にする。"""
    result = "".join(
        c
        for c in filename
        if c not in "/\\" and unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
    )
    result = result.strip(" .")[:limit]
    return result or "file"


def safe_summary(text: str) -> tuple[str, bool]:
    """コードブロック内で表示できる文字列にする。"""
    result = visible(text).replace("`", "\u02cb")
    return result, result != text
