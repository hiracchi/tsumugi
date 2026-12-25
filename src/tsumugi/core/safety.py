"""パスとシェルコマンドの安全検査(docs/DESIGN.md 4.3 節)。

シェルの検査は `my-discord-chatbot` の `validator.py` のうち、ブラックリスト、危険パターン、
区切りごとの検査、コマンド置換のブロックを移植したもの。許可リストは、M3 の
`policy/ssh_readonly.yaml` で扱うので、ここには持たない。判定できないものは拒否する。
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

MAX_PATH_CHARS = 4096
MAX_COMMAND_CHARS = 4096


class UnsafePathError(ValueError):
    """作業ディレクトリの外に出る、または判定できないパス。"""


def has_control_chars(text: str) -> bool:
    """制御文字や、表示を偽れる書式文字(bidi 制御、ゼロ幅文字など)を含むか。"""
    return any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in text)


def check_path(raw: object, root: Path) -> Path:
    """`raw` が `root` の中を指すことを確かめ、絶対パスにして返す。

    `..`、`~`、制御文字、`root` より下のシンボリックリンクは拒否する。
    """
    if not isinstance(raw, str) or not raw:
        raise UnsafePathError("パスは空でない文字列にしてください")
    if len(raw) > MAX_PATH_CHARS or has_control_chars(raw):
        raise UnsafePathError("パスが長すぎるか、制御文字を含みます")
    if raw.startswith("~"):
        raise UnsafePathError("`~` は使えません")
    path = Path(raw)
    if ".." in path.parts:
        raise UnsafePathError("`..` は使えません")
    base = root.resolve()
    target = path if path.is_absolute() else base / path
    if not target.is_relative_to(base):
        raise UnsafePathError("作業ディレクトリの外です")
    current = base
    for part in target.relative_to(base).parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as e:
            raise UnsafePathError("パスを確認できません") from e
        if stat.S_ISLNK(st.st_mode):
            raise UnsafePathError("シンボリックリンクは使えません")
    return target


# ---- シェル ----

BLOCKED_COMMANDS: frozenset[str] = frozenset(
    {
        "sudo", "su", "doas", "pkexec", "runuser", "passwd", "useradd", "usermod", "userdel",
        "groupadd", "groupdel", "shutdown", "reboot", "poweroff", "halt", "init", "systemctl",
        "service", "kill", "killall", "pkill", "crontab", "at", "mount", "umount", "fdisk",
        "parted", "mkfs", "dd", "iptables", "ufw", "chmod", "chown", "chattr",
    }
)  # fmt: skip

# 別のコマンドを起動でき、ブラックリストを迂回できるもの(安全側で拒否する)
_WRAPPER_COMMANDS: frozenset[str] = frozenset(
    {
        "bash", "sh", "zsh", "dash", "fish", "env", "eval", "exec", "command", "builtin", "source",
        ".", "xargs", "nohup", "nice", "ionice", "timeout", "stdbuf", "setsid", "time", "watch",
        "flock", "chroot", "unshare", "nsenter", "busybox", "if", "then", "else", "elif", "while",
        "until", "for", "do", "case", "coproc", "!",
    }
)  # fmt: skip

_DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\brm\s+(?:\S+\s+)*?(?:-[a-z]*[rf][a-z]*|--recursive|--force)\b"),
        "`rm -rf` 系の削除",
    ),
    (re.compile(r"\bmkfs(\.[a-z0-9_+-]+)?\b"), "ファイルシステムの作成"),
    (re.compile(r"\bdd\b.*\bof=/dev/"), "`dd` によるデバイス書き込み"),
    (re.compile(r":\s*\(\)\s*\{\s*:\|:\s*&\s*\}\s*;\s*:"), "フォークボム"),
)
_SEPARATORS = frozenset({"|", "||", "&&", ";", "&", "|&"})
_REDIRECTS = frozenset({"<", ">", ">>", "<<", "<<<", ">&", "&>", "&>>", "<&", "<>", ">|"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


@dataclass(frozen=True)
class ShellCheck:
    blocked: bool
    reason: str | None = None
    segments: tuple[tuple[str, ...], ...] = ()  # 区切りごとの語(M3 の許可リスト照合用)
    has_redirect: bool = False  # リダイレクトがあるものは、読み取り系として扱わないこと


def _blocked(reason: str) -> ShellCheck:
    return ShellCheck(True, reason)


def _dangerous(text: str) -> str | None:
    lowered = text.lower()
    for pattern, reason in _DANGEROUS_PATTERNS:
        if pattern.search(lowered):
            return f"危険なパターン: {reason}"
    return None


def check_shell(command: str) -> ShellCheck:
    """シェルに渡す文字列を検査する。`blocked` なら L4。"""
    if not command.strip() or len(command) > MAX_COMMAND_CHARS:
        return _blocked("コマンドが空か、長すぎます")
    if has_control_chars(command):
        return _blocked("改行や制御文字は使えません")
    if any(s in command for s in ("`", "$(", "<(", ">(")):
        return _blocked("コマンド置換は使えません")
    if "$'" in command or '$"' in command:
        return _blocked("`$'...'` と `$\"...\"` の引用は、中身を判定できないので使えません")
    if reason := _dangerous(command):
        return _blocked(reason)

    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return _blocked("コマンドを解析できません")

    segments: list[list[str]] = [[]]
    has_redirect = False
    for token in tokens:
        if token in _SEPARATORS:
            segments.append([])
        elif token in _REDIRECTS:
            # `>out reboot` や `2>x sudo` は、後ろの語がコマンドになる
            if not segments[-1] or (len(segments[-1]) == 1 and segments[-1][0].isdigit()):
                return _blocked("リダイレクトで始まるコマンドは使えません")
            has_redirect = True
        elif token and all(c in "();<>|&" for c in token):
            return _blocked("対応していない構文です")
        else:
            segments[-1].append(token)

    result: list[tuple[str, ...]] = []
    for segment in segments:
        if not segment:
            continue
        first = segment[0]
        if _ASSIGNMENT_RE.match(first):
            return _blocked("環境変数の代入は使えません")
        name = first.rsplit("/", 1)[-1].lower()
        if not name or any(c in name for c in "${}*?[]\\"):
            return _blocked("コマンド名を判定できません")
        if name in BLOCKED_COMMANDS or name.startswith("mkfs."):
            return _blocked(f"危険なコマンド: {name}")
        if name in _WRAPPER_COMMANDS:
            return _blocked(f"別のコマンドを起動するコマンドは使えません: {name}")
        # 引用符やエスケープを解いた語でも調べる(`'rm' -rf`、`r\\m -rf` など)
        if reason := _dangerous(" ".join(segment)):
            return _blocked(reason)
        result.append(tuple(segment))
    if not result:
        return _blocked("コマンドがありません")
    return ShellCheck(False, None, tuple(result), has_redirect)
