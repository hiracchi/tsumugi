"""ユーザーごとの分離: 作業ディレクトリ、memory、添付、履歴の分離単位(docs/DESIGN.md 5.3 節)。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tsumugi.core.types import InboundMessage, PrincipalId, is_valid_principal

_PLACEHOLDER_RE = re.compile(r"\$\{([^}]*)\}")


class IsolationError(ValueError):
    """分離を保てないので、処理を続けられない。"""


def safe_principal_name(principal: PrincipalId) -> str:
    """主体 ID を、ファイル名に使える形にする(`discord:1` → `discord_1`)。

    基盤名は `_` を含まないので、異なる ID が同じ名前になることはない。
    """
    if not is_valid_principal(principal):
        raise IsolationError(f"主体 ID の形式が不正です: {principal!r}")
    return principal.replace(":", "_", 1)


class UserPaths:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir = data_dir.resolve()

    def _directory(self, *parts: str) -> Path:
        current = self._data_dir
        for part in parts:
            current = current / part
            current.mkdir(mode=0o700, exist_ok=True)
            if current.is_symlink():
                raise IsolationError(f"分離用のディレクトリがシンボリックリンクです: {current}")
        return current

    def workspace(self, principal: PrincipalId) -> Path:
        return self._directory("workspace", safe_principal_name(principal))

    def attachments_dir(self, principal: PrincipalId) -> Path:
        return self._directory("attachments", safe_principal_name(principal))

    def memory_file(self, principal: PrincipalId) -> Path:
        path = self._directory("memory") / f"{safe_principal_name(principal)}.json"
        if path.is_symlink():
            raise IsolationError(f"memory のファイルがシンボリックリンクです: {path}")
        return path

    def expand(self, template: str, principal: PrincipalId) -> str:
        """設定の `${user_workspace}`、`${user_memory_file}` を実パスに展開する。"""

        def replace(m: re.Match[str]) -> str:
            if m.group(1) == "user_workspace":
                return str(self.workspace(principal))
            if m.group(1) == "user_memory_file":
                return str(self.memory_file(principal))
            raise IsolationError(f"未知の変数です: {m.group(0)}")

        return _PLACEHOLDER_RE.sub(replace, template)


@dataclass(frozen=True)
class HistoryKey:
    platform: str
    principal: PrincipalId
    thread_id: str | None  # user_thread のときだけ。スレッド外はチャンネル ID

    @property
    def isolation_key(self) -> str:
        return json.dumps([self.platform, self.principal, self.thread_id])


def history_key(isolation: Literal["user", "user_thread"], msg: InboundMessage) -> HistoryKey:
    """履歴の分離単位。どちらの方式でも、ほかのユーザーとは共有しない。"""
    safe_principal_name(msg.principal)
    thread = None
    if isolation == "user_thread":
        thread = msg.thread_id or msg.channel_id
    return HistoryKey(msg.platform, msg.principal, thread)
